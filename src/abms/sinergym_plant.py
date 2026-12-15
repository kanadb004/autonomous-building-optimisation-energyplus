"""Sinergym 5zone plant behind the SimulationRunner interface.

The same controllers, guardrails, telemetry columns and decision log as the
native runner. One env.step is one 15-minute zone timestep.
"""

import sys
import traceback
from types import SimpleNamespace
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from abms import guardrails
from abms.simulation import SimulationRunner
from abms.telemetry import ZONE_NAMES

STEP_MINUTES = 15
J_PER_KWH = 3.6e6
WEEK_YEAR = 1991  # Sinergym's weather year


def runperiod_for_window(window, year: int = WEEK_YEAR) -> tuple:
    """[month0, day0, month1, day1] (the config form) -> Sinergym runperiod."""
    m0, d0, m1, d1 = window
    return (d0, m0, year, d1, m1, year)


def record_from_obs(obs_dict: dict, timestamp: datetime, run_id: str, mode: str, cumulative_kwh: float) -> dict:
    """One telemetry row (telemetry.FIELDNAMES) from a Sinergym observation.

    obs_dict needs temp_z1..5 and occ_z1..5 (the extra variables the runner
    requests). total_electricity_HVAC is an interval value in J. The plant
    is all-electric, so the gas columns are zero.
    """
    interval_kwh = float(obs_dict["total_electricity_HVAC"]) / J_PER_KWH
    record = {
        "timestamp": timestamp.isoformat(),
        "run_id": run_id,
        "mode": mode,
        "outdoor_temp_c": float(obs_dict["outdoor_temperature"]),
        "heating_setpoint_c": round(float(obs_dict["heating_setpoint"]), 4),
        "cooling_setpoint_c": round(float(obs_dict["cooling_setpoint"]), 4),
        "hvac_electricity_interval_kwh": interval_kwh,
        "hvac_electricity_cumulative_kwh": cumulative_kwh + interval_kwh,
        "hvac_gas_interval_kwh": 0.0,
        "hvac_gas_cumulative_kwh": 0.0,
    }
    for i, zone in enumerate(ZONE_NAMES, 1):
        record[f"zone_temp_c_{zone}"] = float(obs_dict[f"temp_z{i}"])
        record[f"zone_occupant_count_{zone}"] = float(obs_dict[f"occ_z{i}"])
    return record


def make_env(env_id, runperiod, workspace: Path, mute_console: bool = False):
    """The Sinergym env with the zone temperature and occupancy variables and the
    seasonal comfort bands in its reward. Shared by the runner and RL training."""
    import gymnasium as gym
    import sinergym  # noqa: F401  (registers the environments)
    import sinergym.config.modeling as modeling
    import sinergym.simulators.eplus as sg_eplus
    import sinergym.utils.logger as sg_logger
    from tqdm import tqdm

    # Sinergym fixes its workspace root at import time; point it here instead.
    workspace.mkdir(parents=True, exist_ok=True)
    modeling.CWD = str(workspace)
    if mute_console:
        # The MCP server's stdout is the protocol channel. Sinergym writes
        # its logs and progress bar there, so send both to stderr.
        sg_logger.TqdmLoggingHandler.emit = lambda h, r: tqdm.write(h.format(r), file=sys.stderr)
        sg_eplus.sys = SimpleNamespace(stdout=sys.stderr)

    base = gym.spec(env_id).kwargs["variables"]
    variables = {k: v for k, v in base.items() if k not in ("air_temperature", "people_occupant")}
    for i, zone in enumerate(ZONE_NAMES, 1):
        variables[f"temp_z{i}"] = ("Zone Air Temperature", zone)
        variables[f"occ_z{i}"] = ("Zone People Occupant Count", zone)
    # Start from the registered reward parameters; only the variable names and
    # comfort bands change.
    reward_kwargs = {
        **gym.spec(env_id).kwargs["reward_kwargs"],
        "temperature_variables": [f"temp_z{i}" for i in range(1, 6)],
        "energy_variables": ["HVAC_electricity_demand_rate"],
        "range_comfort_winter": (20.0, 23.5),
        "range_comfort_summer": (23.0, 26.0),
    }
    return gym.make(
        env_id,
        variables=variables,
        reward_kwargs=reward_kwargs,
        building_config={"runperiod": runperiod, "timesteps_per_hour": 60 // STEP_MINUTES},
    )


class SinergymRunner(SimulationRunner):
    def __init__(self, *, env_id, seed, runperiod, output_dir, run_id, limits=guardrails.SINERGYM_5ZONE_LIMITS, **kwargs):
        super().__init__(
            idf_path=Path("."), epw_path=Path("."), output_dir=output_dir, run_id=run_id, limits=limits, **kwargs
        )
        if not self.controller.actuates:
            raise ValueError("no static baseline on Sinergym; use the RBC5Zone controller as the reference")
        self.env_id = env_id
        self.seed = seed
        self.runperiod = runperiod
        self._action = None
        self._action_bounds = None  # (low, high) of the env, set when it exists

    def _plant_clipped(self, heating_c: float, cooling_c: float) -> bool:
        if self._action_bounds is None:
            return False
        low, high = self._action_bounds
        return not (low[0] <= heating_c <= high[0] and low[1] <= cooling_c <= high[1])

    def _apply_setpoints(self, state, heating_c: float, cooling_c: float) -> None:
        self._action = (heating_c, cooling_c)

    def _run(self) -> None:
        try:
            self._run_env()
        except Exception:
            self._log_callback_exception("sinergym run")
            self.fatal_error = traceback.format_exc()
        finally:
            self.telemetry.close()
            self._decision_log_file.close()

    def _make_env(self):
        return make_env(self.env_id, self.runperiod, self.output_dir / "sinergym", self.mute_console)

    def _run_env(self) -> None:
        env = self._make_env()
        try:
            names = env.unwrapped.observation_variables
            low, high = env.action_space.low, env.action_space.high
            self._action_bounds = (low, high)
            d0, m0, y0 = self.runperiod[:3]
            start = datetime(y0, m0, d0)
            obs, _ = env.reset(seed=self.seed)
            k = 0
            while True:
                ts = start + timedelta(minutes=STEP_MINUTES * (k + 1))
                record = record_from_obs(
                    dict(zip(names, obs)), ts, self.run_id, self.mode, self._cumulative_hvac_kwh
                )
                self._cumulative_hvac_kwh = record["hvac_electricity_cumulative_kwh"]
                self.telemetry.append(record)
                if self.on_state is not None:
                    self.on_state(record)
                if self._applied_heating_c is None:
                    # The reset setpoints come from the IDF and can lie outside the
                    # action space; seed the max-step rule with in-bounds values.
                    lim = self.limits
                    self._applied_heating_c = min(max(record["heating_setpoint_c"], lim.heating_min_c), lim.heating_max_c)
                    self._applied_cooling_c = min(max(record["cooling_setpoint_c"], lim.cooling_min_c), lim.cooling_max_c)
                self._maybe_decide(None, ts, record)

                action = np.clip(np.array(self._action, dtype=np.float32), low, high)
                obs, _, terminated, truncated, _ = env.step(action)
                k += 1
                if terminated or truncated:
                    break  # the final obs repeats the last meter record
        finally:
            env.close()
