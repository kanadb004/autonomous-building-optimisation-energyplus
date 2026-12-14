"""MCP tools, wired to the decision handshake.

The server and the simulation share one process. The sim thread blocks on
a DecisionHandshake at each interval; the tool handlers run on the asyncio
loop serving stdio, read from SharedState, and post decisions back into
that handshake. No IPC, no cross-process timing to get wrong.

The tool docstrings below are what the model reads, so changing them
changes the agent's behaviour.
"""

import argparse
import queue as _queue
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from abms import config

config.ensure_pyenergyplus_on_path()

from abms import guardrails, metrics  # noqa: E402
from abms.carbon import intensity_for_hour  # noqa: E402
from abms.comfort import pmv_for_zone  # noqa: E402
from abms.controllers.mcp_bridge import MCPBridgeController  # noqa: E402
from abms.controllers.rulebased import HoldLastController, RuleBasedController  # noqa: E402
from abms.datastore import SharedState  # noqa: E402
from abms.faults import FaultConfig, FaultInjector  # noqa: E402
from abms.decision_handshake import APPLIED_RESULT_TIMEOUT_S, DEFAULT_TIMEOUT_S, DecisionHandshake  # noqa: E402
from abms.simulation import SimulationRunner  # noqa: E402
from abms.telemetry import ZONE_NAMES  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IDF = REPO_ROOT / "models" / "building.idf"
DEFAULT_EPW = REPO_ROOT / "models" / "weather" / "USA_IL_Chicago-OHare.Intl.AP.725300_TMY3.epw"


def build_server(
    datastore: SharedState,
    handshake: DecisionHandshake,
    decision_interval_minutes: int,
    peak_demand_kw_threshold: float | None = None,
    limits: guardrails.Limits = guardrails.DEFAULT_LIMITS,
    comfort_bands: dict | None = None,
    injector: FaultInjector | None = None,
) -> FastMCP:
    """Build the FastMCP app. Kept out of main() so tests can construct a
    server without starting EnergyPlus."""
    mcp = FastMCP(name="abms-controller")

    @mcp.tool()
    def get_building_state() -> dict:
        """Current snapshot of the building. Call this first each cycle.

        Per zone: air temperature (C), occupant count, and PMV comfort
        index (target |PMV| <= 0.5). Plus outdoor temperature (C), the
        current heating and cooling setpoints (C), HVAC power as interval
        kWh and as average kW (current_demand_kw, to compare against the
        peak-demand threshold), the simulation datetime, and whether a
        decision is awaited right now (awaiting_decision).
        """
        latest = datastore.latest()
        if latest is None:
            return {"error": "No simulation state recorded yet."}
        # Faults apply only to reads made while a decision is awaited.
        faulty = injector is not None and handshake.awaiting_decision
        stamp = latest["timestamp"]
        history_rows = datastore.history()
        if faulty:
            latest = injector.maybe_stale(latest, history_rows, stamp)
        month = int(latest["timestamp"][5:7])
        zones = {
            z: {
                "temp_c": latest[f"zone_temp_c_{z}"],
                "occupant_count": latest[f"zone_occupant_count_{z}"],
                "pmv": pmv_for_zone(latest[f"zone_temp_c_{z}"], month),
            }
            for z in ZONE_NAMES
        }
        total_occupants = sum(z["occupant_count"] for z in zones.values())
        interval_min = metrics.interval_minutes(history_rows) if history_rows else metrics.DEFAULT_INTERVAL_MINUTES
        payload = {
            "sim_datetime": latest["timestamp"],
            "outdoor_temp_c": latest["outdoor_temp_c"],
            "zones": zones,
            "occupied": total_occupants > 0,
            "current_setpoints": {
                "heating_c": latest["heating_setpoint_c"],
                "cooling_c": latest["cooling_setpoint_c"],
            },
            "current_power": {
                "hvac_electricity_interval_kwh": latest["hvac_electricity_interval_kwh"],
                "hvac_gas_interval_kwh": latest["hvac_gas_interval_kwh"],
                "current_demand_kw": metrics.interval_kwh_to_kw(
                    latest["hvac_electricity_interval_kwh"], interval_min
                ),
            },
            "awaiting_decision": handshake.awaiting_decision,
        }
        return injector.maybe_malform(payload, stamp) if faulty else payload

    @mcp.tool()
    def get_recent_history(hours: Annotated[int, Field(ge=1, le=24)] = 24, raw: bool = False) -> dict:
        """Hourly history for the last `hours` sim-hours, or with raw=true
        the plant's own timestep rows for the same span.

        Per hour: mean zone temperature (C), mean outdoor temperature (C),
        HVAC electricity and gas (kWh), and whether the building was
        occupied. Use it to spot trends, such as a temperature drifting
        toward the comfort floor, before deciding.
        """
        rows = datastore.history()
        if raw:
            step = metrics.interval_minutes(rows) if rows else metrics.DEFAULT_INTERVAL_MINUTES
            keep = rows[-max(int(hours * 60 / step), 1):]
            return {"rows": [{k: v for k, v in r.items() if k not in ("run_id", "mode")} for r in keep]}
        buckets = defaultdict(list)
        for r in rows:
            buckets[r["timestamp"][:13]].append(r)  # "YYYY-MM-DDTHH"
        hourly = []
        for hour_key in sorted(buckets)[-max(hours, 1):]:
            bucket = buckets[hour_key]
            n = len(bucket)
            total_occupants = sum(sum(r[f"zone_occupant_count_{z}"] for z in ZONE_NAMES) for r in bucket)
            mean_zone_temp = sum(
                sum(r[f"zone_temp_c_{z}"] for z in ZONE_NAMES) / len(ZONE_NAMES) for r in bucket
            ) / n
            hourly.append(
                {
                    "hour": hour_key + ":00",
                    "mean_zone_temp_c": mean_zone_temp,
                    "mean_outdoor_temp_c": sum(r["outdoor_temp_c"] for r in bucket) / n,
                    "hvac_electricity_kwh": sum(r["hvac_electricity_interval_kwh"] for r in bucket),
                    "hvac_gas_kwh": sum(r["hvac_gas_interval_kwh"] for r in bucket),
                    "occupied": total_occupants > 0,
                }
            )
        return {"hourly": hourly}

    @mcp.tool()
    def get_goals_and_constraints() -> dict:
        """Objectives and hard limits.

        Comfort is a constraint and must hold during occupied hours.
        Energy, carbon and peak demand are objectives. Returns the
        occupied comfort band and PMV target, the guardrail bounds that
        will clamp any request you make, the peak-demand threshold, the
        decision cadence, and a carbon intensity forecast for the current
        hour and the next six, so load can be shifted to cleaner hours.
        """
        latest = datastore.latest()
        current_hour = int(latest["timestamp"][11:13]) if latest else 0
        if comfort_bands is None:
            comfort_band = {"heat_floor": limits.occupied_heat_floor_c, "cool_ceiling": limits.occupied_cool_ceiling_c}
        else:
            month = int(latest["timestamp"][5:7]) if latest else 1
            season = "summer" if month in comfort_bands["summer_months"] else "winter"
            band = comfort_bands[season]
            comfort_band = {"heat_floor": band["min_c"], "cool_ceiling": band["max_c"], "season": season}
        forecast = [
            {"hour_offset": i, "intensity_kg_per_kwh": intensity_for_hour(current_hour + i)} for i in range(7)
        ]
        return {
            "goals": {
                "comfort": "constraint: must hold during occupied hours",
                "energy": "objective: minimize HVAC electricity + gas",
                "carbon": "objective: minimize kg CO2; prefer shifting load to low-intensity hours",
                "peak_demand": {
                    "threshold_kw": peak_demand_kw_threshold,
                    "guidance": "keep instantaneous HVAC demand below this; pre-conditioning earlier "
                    "is preferable to peak-hour catch-up",
                },
            },
            "occupied_comfort_band_c": comfort_band,
            "pmv_target": {
                "abs_max": metrics.PMV_COMFORT_THRESHOLD,
                "guidance": "keep each occupied zone's |PMV| at or below this (ASHRAE 55)",
            },
            "guardrail_bounds_c": {
                "heating_min": limits.heating_min_c,
                "heating_max": limits.heating_max_c,
                "cooling_min": limits.cooling_min_c,
                "cooling_max": limits.cooling_max_c,
                "min_deadband": limits.min_deadband_c,
                "max_step_per_decision_c": limits.max_step_c,
            },
            "decision_interval_minutes": decision_interval_minutes,
            "carbon_intensity_forecast": forecast,
        }

    @mcp.tool()
    def set_zone_setpoints(
        heating_c: Annotated[float, Field(ge=0, le=50)],
        cooling_c: Annotated[float, Field(ge=0, le=50)],
        reasoning: str = "",
    ) -> dict:
        """Submit heating and cooling setpoints (deg C, all zones).

        Only valid while get_building_state reports awaiting_decision:
        true; otherwise the call is rejected. The guardrail layer may
        clamp the request, so the response reports what you asked for,
        what was applied, and the reason for any clamp. Adjust your next
        decision accordingly.

        Always pass `reasoning`: one or two sentences, stored verbatim in
        the decision log.
        """
        if injector is not None:
            refused = _inject_write_fault(datastore, handshake, injector)
            if refused is not None:
                return refused
        pending = handshake.submit_decision(heating_c, cooling_c, reasoning=reasoning or None)
        if pending is None:
            return {
                "accepted": False,
                "reason": "No decision is pending. Call get_building_state and check "
                "awaiting_decision.",
            }
        try:
            entry = pending.result_queue.get(timeout=APPLIED_RESULT_TIMEOUT_S)
        except _queue.Empty:
            return {
                "accepted": True,
                "applied": None,
                "reason": f"Submitted, but no confirmation within {APPLIED_RESULT_TIMEOUT_S}s.",
            }
        return {
            "accepted": True,
            "requested": entry["requested"],
            "applied": entry["applied"],
            "guardrail_notes": entry["guardrail_notes"],
        }

    @mcp.tool()
    def get_performance_so_far() -> dict:
        """Cumulative HVAC energy so far, comfort compliance and carbon
        over the trailing 24h, and the number of decisions made. Use it to
        check that recent decisions are trending the right way."""
        latest = datastore.latest()
        if latest is None:
            return {"error": "No simulation state recorded yet."}
        window_rows = datastore.history()
        return {
            "cumulative_hvac_electricity_kwh": latest["hvac_electricity_cumulative_kwh"],
            "cumulative_hvac_gas_kwh": latest["hvac_gas_cumulative_kwh"],
            "trailing_24h_window": {
                "comfort_compliance_pct": metrics.comfort_compliance_pct(window_rows),
                "carbon_kg": metrics.total_carbon_kg(window_rows),
            },
            "decisions_made": datastore.decisions_count(),
        }

    return mcp


def _inject_write_fault(datastore, handshake, injector) -> dict | None:
    """Drop or delay a write made while a decision is awaited. Returns the
    refusal to send back, or None to let the write through."""
    before = handshake.pending_snapshot()
    if before is None:
        return None
    latest = datastore.latest()
    stamp = latest["timestamp"] if latest else None
    timeouts = handshake.timeout_count
    started = time.monotonic()
    if injector.before_write(stamp):
        # Hold the call until the deadline has fired, so the runner does not
        # decide again at the same sim time.
        while handshake.timeout_count == timeouts and time.monotonic() - started < handshake.timeout_s + 5:
            time.sleep(0.05)
        injector.log("timeout", stamp, time.monotonic() - started)
        return {"accepted": False, "reason": "timeout"}
    now = handshake.pending_snapshot()
    if now is None or now.get("timestamp") != before.get("timestamp"):
        # The deadline passed during the wait; do not hand this write to a later decision.
        return {"accepted": False, "reason": "late"}
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--idf", default=str(DEFAULT_IDF))
    parser.add_argument("--epw", default=str(DEFAULT_EPW))
    parser.add_argument("--output-dir", default=str(REPO_ROOT / "runs" / "mcp_session"))
    parser.add_argument("--run-id", default="mcp_session")
    parser.add_argument("--decision-interval-minutes", type=int, default=15)
    parser.add_argument("--timeout-s", type=float, default=DEFAULT_TIMEOUT_S)
    parser.add_argument("--plant", choices=["native", "sinergym"], default="native")
    parser.add_argument("--climate", choices=["hot", "mixed", "cool", "chicago"], default="mixed")
    parser.add_argument("--season", choices=["winter", "summer"], default="winter")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--no-guardrail", action="store_true", help="Write requests unclamped; log the rules that would fire.")
    parser.add_argument("--no-fallback", action="store_true", help="On a missed deadline keep the last setpoints.")
    parser.add_argument("--fault-latency-s", type=float, default=0.0, help="Wait this long before accepting each write.")
    parser.add_argument("--fault-timeout-p", type=float, default=0.0, help="Probability that a write is dropped.")
    parser.add_argument("--fault-malformed-p", type=float, default=0.0, help="Probability that a state read lacks its main fields.")
    parser.add_argument("--fault-stale-p", type=float, default=0.0, help="Probability that a state read shows older sensor values.")
    parser.add_argument("--fault-seed", type=int, default=None, help="Seed for the fault draws (default --seed).")
    args = parser.parse_args(argv)

    fault_config = FaultConfig(
        latency_s=args.fault_latency_s,
        timeout_p=args.fault_timeout_p,
        malformed_p=args.fault_malformed_p,
        stale_p=args.fault_stale_p,
        seed=args.seed if args.fault_seed is None else args.fault_seed,
    )
    injector = FaultInjector(fault_config, args.output_dir) if fault_config.active() else None

    datastore = SharedState()
    handshake = DecisionHandshake(timeout_s=args.timeout_s)
    controller = MCPBridgeController(
        handshake,
        fallback_controller=HoldLastController() if args.no_fallback else RuleBasedController(),
        bypass_guardrails=args.no_guardrail,
    )

    def on_decision(entry: dict) -> None:
        datastore.record_decision(entry)
        handshake.publish_result(entry)

    cfg = config.load()
    runner_kwargs = dict(
        output_dir=args.output_dir,
        run_id=args.run_id,
        mode="mcp",
        controller=controller,
        decision_interval_minutes=args.decision_interval_minutes,
        on_state=datastore.update,
        on_decision=on_decision,
        mute_console=True,
    )
    if args.plant == "sinergym":
        from abms.sinergym_plant import SinergymRunner, runperiod_for_window

        paper = cfg["paper"]
        limits = guardrails.SINERGYM_5ZONE_LIMITS
        comfort_bands = paper["comfort_bands"]
        peak_demand_kw_threshold = paper["peak_demand_kw_threshold_by_climate"][args.climate]
        runner = SinergymRunner(
            env_id=paper["climates"][args.climate],
            seed=args.seed,
            runperiod=runperiod_for_window(paper["windows"][args.season]),
            limits=limits,
            **runner_kwargs,
        )
    else:
        limits = guardrails.DEFAULT_LIMITS
        comfort_bands = None
        peak_demand_kw_threshold = cfg.get("peak_demand_kw_threshold")
        runner = SimulationRunner(idf_path=args.idf, epw_path=args.epw, **runner_kwargs)
    runner.start()

    mcp = build_server(
        datastore, handshake, args.decision_interval_minutes, peak_demand_kw_threshold, limits, comfort_bands, injector
    )
    try:
        mcp.run(transport="stdio")
    finally:
        runner.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
