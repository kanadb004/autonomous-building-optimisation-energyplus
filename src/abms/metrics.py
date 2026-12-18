"""Energy, comfort and carbon comparison, and the summary.json writer.

Reads the telemetry CSVs written by SimulationRunner and compares them.
"""

import csv
import json
import math
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from abms.carbon import gas_kwh_to_kg_co2, kwh_to_kg_co2
from abms.comfort import pmv_for_zone
from abms.guardrails import OCCUPIED_COOL_CEILING_C, OCCUPIED_HEAT_FLOOR_C
from abms.telemetry import ZONE_NAMES

# ASHRAE 55: |PMV| at or below this counts as comfortable.
PMV_COMFORT_THRESHOLD = 0.5

# Used when there are too few rows to derive the interval from timestamps.
# Matches this model's Timestep,4.
DEFAULT_INTERVAL_MINUTES = 15.0


def load_telemetry(csv_path) -> list:
    with open(csv_path, newline="") as f:
        return list(csv.DictReader(f))


def interval_minutes(rows: list) -> float:
    """Timestep length from the first two timestamps. Falls back to the
    default if there aren't enough rows, and says so."""
    if len(rows) < 2:
        print(f"[metrics] interval_minutes: {len(rows)} row(s), defaulting to {DEFAULT_INTERVAL_MINUTES} min", file=sys.stderr)
        return DEFAULT_INTERVAL_MINUTES
    t0 = datetime.fromisoformat(rows[0]["timestamp"])
    t1 = datetime.fromisoformat(rows[1]["timestamp"])
    delta = (t1 - t0).total_seconds() / 60.0
    if delta <= 0:
        print(f"[metrics] interval_minutes: non-positive delta ({delta}), defaulting to {DEFAULT_INTERVAL_MINUTES} min", file=sys.stderr)
        return DEFAULT_INTERVAL_MINUTES
    return delta


def interval_kwh_to_kw(interval_kwh: float, interval_min: float) -> float:
    """Average kW implied by an interval kWh reading. Everything that deals
    in peak demand goes through here."""
    return float(interval_kwh) * 60.0 / interval_min


def total_electricity_kwh(rows: list) -> float:
    return sum(float(r["hvac_electricity_interval_kwh"]) for r in rows)


def total_gas_kwh(rows: list) -> float:
    return sum(float(r["hvac_gas_interval_kwh"]) for r in rows)


def total_hvac_kwh(rows: list) -> float:
    """Electricity plus gas. Setback mostly saves gas in winter, so
    electricity alone understates the saving."""
    return total_electricity_kwh(rows) + total_gas_kwh(rows)


def total_carbon_kg(rows: list) -> float:
    total = 0.0
    for r in rows:
        hour = int(r["timestamp"][11:13])
        total += kwh_to_kg_co2(float(r["hvac_electricity_interval_kwh"]), hour)
        total += gas_kwh_to_kg_co2(float(r["hvac_gas_interval_kwh"]))
    return total


def comfort_compliance_pct(rows: list) -> float:
    """Percent of occupied zone-timesteps inside the comfort band.

    Occupancy is counted per zone, not building-wide.
    """
    occupied_count = 0
    compliant_count = 0
    for r in rows:
        for zone in ZONE_NAMES:
            occupants = float(r[f"zone_occupant_count_{zone}"])
            if occupants <= 0:
                continue
            occupied_count += 1
            temp = float(r[f"zone_temp_c_{zone}"])
            if OCCUPIED_HEAT_FLOOR_C <= temp <= OCCUPIED_COOL_CEILING_C:
                compliant_count += 1
    if occupied_count == 0:
        return 100.0
    return 100.0 * compliant_count / occupied_count


def pmv_stats(rows: list) -> dict:
    """PMV mean, mean absolute, and percent within band, over occupied
    zone-timesteps only."""
    occupied_count = 0
    pmv_sum = 0.0
    pmv_abs_sum = 0.0
    within_count = 0
    for r in rows:
        month = int(r["timestamp"][5:7])
        for zone in ZONE_NAMES:
            occupants = float(r[f"zone_occupant_count_{zone}"])
            if occupants <= 0:
                continue
            occupied_count += 1
            temp = float(r[f"zone_temp_c_{zone}"])
            value = pmv_for_zone(temp, month)
            pmv_sum += value
            pmv_abs_sum += abs(value)
            if abs(value) <= PMV_COMFORT_THRESHOLD:
                within_count += 1
    if occupied_count == 0:
        return {"pmv_mean": 0.0, "pmv_mean_abs": 0.0, "pmv_within_pct": 100.0}
    return {
        "pmv_mean": pmv_sum / occupied_count,
        "pmv_mean_abs": pmv_abs_sum / occupied_count,
        "pmv_within_pct": 100.0 * within_count / occupied_count,
    }


def peak_demand_kw(rows: list, interval_min: float | None = None) -> tuple:
    """Peak interval-average kW and when it happened."""
    if not rows:
        return 0.0, None
    im = interval_min if interval_min is not None else interval_minutes(rows)
    best_kw, best_ts = float("-inf"), None
    for r in rows:
        kw = interval_kwh_to_kw(r["hvac_electricity_interval_kwh"], im)
        if kw > best_kw:
            best_kw, best_ts = kw, r["timestamp"]
    return best_kw, best_ts


def pct_intervals_above_threshold(rows: list, threshold_kw: float, interval_min: float | None = None) -> float:
    """Percent of timesteps whose average kW exceeds threshold_kw."""
    if not rows:
        return 0.0
    im = interval_min if interval_min is not None else interval_minutes(rows)
    above = sum(1 for r in rows if interval_kwh_to_kw(r["hvac_electricity_interval_kwh"], im) > threshold_kw)
    return 100.0 * above / len(rows)


def summarize_run(run_dir, peak_demand_kw_threshold: float | None = None, window: tuple = (None, None)) -> dict:
    rows = rows_in_window(load_telemetry(Path(run_dir) / "telemetry.csv"), window)
    im = interval_minutes(rows) if rows else DEFAULT_INTERVAL_MINUTES
    peak_kw, peak_at = peak_demand_kw(rows, im)
    summary = {
        "run_id": rows[0]["run_id"] if rows else None,
        "mode": rows[0]["mode"] if rows else None,
        "total_hvac_kwh": total_hvac_kwh(rows),
        "total_electricity_kwh": total_electricity_kwh(rows),
        "total_gas_kwh": total_gas_kwh(rows),
        "carbon_kg": total_carbon_kg(rows),
        "comfort_compliance_pct": comfort_compliance_pct(rows),
        "zone_timesteps": len(rows),
        "peak_demand_kw": peak_kw,
        "peak_demand_at": peak_at,
        **pmv_stats(rows),
    }
    if peak_demand_kw_threshold is not None:
        summary["pct_intervals_above_threshold"] = pct_intervals_above_threshold(
            rows, peak_demand_kw_threshold, im
        )
    return summary


def compare_runs(baseline_dir, controlled_dir, peak_demand_kw_threshold: float | None = None) -> dict:
    baseline = summarize_run(baseline_dir, peak_demand_kw_threshold)
    controlled = summarize_run(controlled_dir, peak_demand_kw_threshold)
    return {
        "baseline": baseline,
        "controlled": controlled,
        "comparison": _comparison(baseline, controlled),
    }


def _comparison(baseline: dict, controlled: dict) -> dict:
    energy_saved_kwh = baseline["total_hvac_kwh"] - controlled["total_hvac_kwh"]
    energy_saved_pct = (
        100.0 * energy_saved_kwh / baseline["total_hvac_kwh"] if baseline["total_hvac_kwh"] else 0.0
    )
    carbon_avoided_kg = baseline["carbon_kg"] - controlled["carbon_kg"]
    carbon_avoided_pct = (
        100.0 * carbon_avoided_kg / baseline["carbon_kg"] if baseline["carbon_kg"] else 0.0
    )
    peak_demand_reduction_kw = baseline["peak_demand_kw"] - controlled["peak_demand_kw"]
    peak_demand_reduction_pct = (
        100.0 * peak_demand_reduction_kw / baseline["peak_demand_kw"] if baseline["peak_demand_kw"] else 0.0
    )
    return {
        "energy_saved_kwh": energy_saved_kwh,
        "energy_saved_pct": energy_saved_pct,
        "carbon_avoided_kg": carbon_avoided_kg,
        "carbon_avoided_pct": carbon_avoided_pct,
        "comfort_compliance_delta_pct": controlled["comfort_compliance_pct"] - baseline["comfort_compliance_pct"],
        "peak_demand_reduction_kw": peak_demand_reduction_kw,
        "peak_demand_reduction_pct": peak_demand_reduction_pct,
        "pmv_within_delta_pct": controlled["pmv_within_pct"] - baseline["pmv_within_pct"],
    }


def compare_three(baseline_dir, rulebased_dir, ai_dir, peak_demand_kw_threshold: float | None = None) -> dict:
    """Baseline vs rule-based vs AI over the same period.

    Reuses the pairwise math from compare_runs so the two summaries can't
    disagree.
    """
    baseline = summarize_run(baseline_dir, peak_demand_kw_threshold)
    rulebased = summarize_run(rulebased_dir, peak_demand_kw_threshold)
    ai = summarize_run(ai_dir, peak_demand_kw_threshold)
    return {
        "baseline": baseline,
        "rulebased": rulebased,
        "ai": ai,
        "comparison": {
            "rulebased_vs_baseline": _comparison(baseline, rulebased),
            "ai_vs_baseline": _comparison(baseline, ai),
        },
    }


def write_summary(summary: dict, output_path) -> None:
    Path(output_path).write_text(json.dumps(summary, indent=2))


# ---------------------------------------------------------------------------
# Paper metrics: seasonal comfort, warm-up-aware peak, decision-level metrics.
# ---------------------------------------------------------------------------

PPD_LIMIT_PCT = 20.0
LLM_SOURCES = ("llm", "llm-native", "structured-after-native-failure")
RUNNER_FALLBACK_SOURCES = ("fallback-ollama-unavailable", "fallback-malformed-output")
GUARDRAIL_RULES = ("bounds", "max_step", "deadband", "occupied_floor", "occupied_ceiling")


def seasonal_band(month: int, bands: dict) -> tuple:
    """(lo, hi) comfort band in C for a month. bands is the paper.comfort_bands config."""
    season = "summer" if month in bands["summer_months"] else "winter"
    return bands[season]["min_c"], bands[season]["max_c"]


def _occupied_zone_temps(rows: list):
    """Yield (month, temp_c) for every occupied zone-timestep."""
    for r in rows:
        month = int(r["timestamp"][5:7])
        for zone in ZONE_NAMES:
            if float(r[f"zone_occupant_count_{zone}"]) > 0:
                yield month, float(r[f"zone_temp_c_{zone}"])


def comfort_kelvin_hours(rows: list, bands: dict, interval_min: float) -> float:
    """Sum of the distance outside the seasonal band, in K*h, over occupied zone-timesteps."""
    dt_h = interval_min / 60.0
    total = 0.0
    for month, temp in _occupied_zone_temps(rows):
        lo, hi = seasonal_band(month, bands)
        total += max(0.0, lo - temp, temp - hi) * dt_h
    return total


def discomfort_zone_hours(rows: list, bands: dict, interval_min: float) -> float:
    """Occupied zone-hours outside the seasonal band."""
    dt_h = interval_min / 60.0
    count = 0
    for month, temp in _occupied_zone_temps(rows):
        lo, hi = seasonal_band(month, bands)
        if temp < lo or temp > hi:
            count += 1
    return count * dt_h


def ppd(pmv: float) -> float:
    """Predicted percentage dissatisfied (ISO 7730), in percent."""
    return 100.0 - 95.0 * math.exp(-0.03353 * pmv**4 - 0.2179 * pmv**2)


def ppd_exceedance_zone_hours(rows: list, interval_min: float, limit_pct: float = PPD_LIMIT_PCT) -> float:
    """Occupied zone-hours with PPD above limit_pct."""
    dt_h = interval_min / 60.0
    count = sum(1 for month, temp in _occupied_zone_temps(rows) if ppd(pmv_for_zone(temp, month)) > limit_pct)
    return count * dt_h


def peak_metrics(rows: list, interval_min: float, threshold_kw: float | None, warmup_hours: float = 2.0) -> dict:
    """Peak kW, exceedance above the threshold and time above it, ignoring
    the first warmup_hours of the run (the same window the threshold was
    derived on)."""
    kept = rows[int(round(warmup_hours * 60.0 / interval_min)) :]
    out = {"peak_warmup_hours": warmup_hours}
    if not kept:
        out.update(peak_demand_kw=0.0, peak_demand_at=None)
    else:
        out["peak_demand_kw"], out["peak_demand_at"] = peak_demand_kw(kept, interval_min)
    if threshold_kw is not None:
        kws = [interval_kwh_to_kw(r["hvac_electricity_interval_kwh"], interval_min) for r in kept]
        above = [kw for kw in kws if kw > threshold_kw]
        out["peak_exceedance_kwh"] = sum(kw - threshold_kw for kw in above) * interval_min / 60.0
        out["time_above_threshold_min"] = len(above) * interval_min
        out["pct_intervals_above_threshold"] = 100.0 * len(above) / len(kws) if kws else 0.0
    return out


def percentile(values: list, q: float) -> float:
    """Linear-interpolated percentile, q in 0..100."""
    if not values:
        return float("nan")
    xs = sorted(values)
    pos = (len(xs) - 1) * q / 100.0
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def is_autonomous(entry: dict | None, event: dict | None, shadow: bool = False) -> bool:
    """True if the decision was applied exactly as the model proposed.

    Needs a valid first reply with no repair, an LLM source (no runner or
    deadline substitute, no native-to-structured switch), no guardrail rule
    fired (shadow_rule_ids when shadow is set), and an accepted, on-time
    write. A plant clip also disqualifies it; it is logged only in the
    no-guardrail arm, since otherwise the guardrail limits equal the plant's
    action space and it cannot fire.
    """
    if entry is None or event is None:
        return False
    if event.get("source") not in ("llm", "llm-native"):
        return False
    if entry.get("decision_source") not in (None, "client"):
        return False
    if event.get("repair_used") or event.get("parse_error") or event.get("native_error_kind") or event.get("truncated"):
        return False
    if event.get("schema_rejected") or event.get("late") or event.get("write_accepted") is not True:
        return False
    if entry.get("plant_clip"):
        return False
    rules = entry.get("shadow_rule_ids") if shadow else entry.get("rule_ids")
    return not rules


FAULT_KINDS = ("timeout", "latency", "malformed", "stale")
OUTCOMES = ("autonomous", "repaired", "guardrail_modified", "fallback")


def decision_outcome(entry: dict | None, event: dict | None, shadow: bool = False) -> str:
    """The one outcome of a decision, first match wins: fallback (something
    other than the model's own proposal was submitted, or it was lost),
    guardrail_modified, repaired (a retry or a native-to-structured switch was
    needed) or autonomous. "autonomous" is exactly is_autonomous."""
    if (
        entry is None
        or event is None
        or entry.get("decision_source") not in (None, "client")
        or event.get("source") not in LLM_SOURCES
        or event.get("schema_rejected")
        or event.get("late")
        or event.get("write_accepted") is not True
    ):
        return "fallback"
    if entry.get("plant_clip") or (entry.get("shadow_rule_ids") if shadow else entry.get("rule_ids")):
        return "guardrail_modified"
    if (
        event.get("repair_used")
        or event.get("parse_error")
        or event.get("native_error_kind")
        or event.get("truncated")
        or event.get("source") == "structured-after-native-failure"
    ):
        return "repaired"
    return "autonomous"


_SUBJECT = r"(?:building|zones?|spaces?|rooms?)"
_UNOCCUPIED_CLAIM = re.compile(
    rf"\bno (?:zones?|spaces?|one|occupants?)\b[^.]*?\boccupied\b|\bnobody\b|\bno occupants\b"
    rf"|\b{_SUBJECT}\s+(?:is|are|remains?)\s+(?:currently\s+)?(?:unoccupied|vacant|empty|not occupied)\b",
    re.I,
)
_OCCUPIED_CLAIM = re.compile(rf"\b{_SUBJECT}\s+(?:is|are|remains?)\s+(?:currently\s+)?occupied\b", re.I)
_ZONE_ID = re.compile(r"\bSPACE\d+-\d+\b", re.I)


def _claims_occupied(text: str) -> bool:
    """A positive "the building is occupied" claim, not "no zones are occupied"."""
    for m in _OCCUPIED_CLAIM.finditer(text):
        if not re.search(r"\bno\s+$", text[: m.start()], re.I):
            return True
    return False


def classify_failures(entry: dict, event: dict | None, state_occupied: bool) -> set:
    """Failure categories one decision falls in (a decision can have several).

    Names: out_of_range, rate_clipped, hallucinated_state, malformed_call,
    ignored_goal, timeout, contradictory. Guardrail-based categories apply
    only to decisions where the model's own proposal was what got checked.
    """
    found = set()
    event = event or {}
    reasoning = entry.get("reasoning") or ""
    llm = event.get("source") in LLM_SOURCES
    rules = set(entry.get("rule_ids") or [])
    if llm:
        if "bounds" in rules:
            found.add("out_of_range")
        if "max_step" in rules:
            found.add("rate_clipped")
        if rules & {"occupied_floor", "occupied_ceiling"}:
            found.add("ignored_goal")
        if "deadband" in rules:
            found.add("contradictory")
        if any(z.upper() not in ZONE_NAMES for z in _ZONE_ID.findall(reasoning)):
            found.add("hallucinated_state")
        elif state_occupied and _UNOCCUPIED_CLAIM.search(reasoning):
            found.add("hallucinated_state")
        elif not state_occupied and _claims_occupied(reasoning):
            found.add("hallucinated_state")
    source = event.get("source")
    if source != "skipped-read-failure" and (
        event.get("parse_error") or event.get("native_error_kind") or event.get("truncated")
    ):
        found.add("malformed_call")
    if entry.get("decision_source") == "deadline_fallback":
        found.add("timeout")
    if source == "fallback-ollama-unavailable" and re.search(r"time(d)? ?out", reasoning, re.I):
        found.add("timeout")
    return found


RUN_CONFIG = "run_config.json"


def write_run_config(run_dir, **fields) -> None:
    """Record how a run was set up, merged into any existing run_config.json."""
    path = Path(run_dir) / RUN_CONFIG
    current = json.loads(path.read_text()) if path.exists() else {}
    current.update(fields)
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, indent=2) + "\n")


def read_run_config(run_dir) -> dict:
    path = Path(run_dir) / RUN_CONFIG
    return json.loads(path.read_text()) if path.exists() else {}


def resolve_window(run_dir, window_start=None, window_days=None) -> tuple:
    """(start, end) datetimes of the metric window, or (None, None) when the
    length is unknown. The start defaults to midnight of the first logged
    decision, the length to period_days in run_config.json."""
    run_dir = Path(run_dir)
    if window_days is None:
        window_days = read_run_config(run_dir).get("period_days")
    if window_days is None:
        return None, None
    if window_start is None:
        first = next(iter(_read_jsonl(run_dir / "decisions.jsonl")), None)
        stamp = first["timestamp"] if first else None
        if stamp is None:
            rows = load_telemetry(run_dir / "telemetry.csv")
            stamp = rows[0]["timestamp"] if rows else None
        if stamp is None:
            return None, None
        window_start = datetime.fromisoformat(stamp).replace(hour=0, minute=0, second=0, microsecond=0)
    elif isinstance(window_start, str):
        window_start = datetime.fromisoformat(window_start)
    return window_start, window_start + timedelta(days=window_days)


def rows_in_window(rows: list, window: tuple) -> list:
    """Telemetry rows are stamped at the end of their interval, so the window
    is (start, end]."""
    start, end = window
    if start is None:
        return rows
    return [r for r in rows if start < datetime.fromisoformat(r["timestamp"]) <= end]


def _in_window(stamp: str, window: tuple) -> bool:
    """Decisions and events are stamped when taken: [start, end)."""
    start, end = window
    return start is None or start <= datetime.fromisoformat(stamp) < end


def _read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _or_none(x: float):
    """NaN (nothing measured) as null."""
    return None if x != x else x


def _pct(n: int, d: int) -> float:
    return 100.0 * n / d if d else 0.0


def own_change_pct(all_entries: list, events_by_time: dict, window: tuple) -> float:
    """Share of model-sourced decisions in the window whose request differs
    from the setpoints applied when the decision was asked (the previous
    decision's applied pair). The first decision of a run has no such pair and
    is left out, as are entries without both pairs."""
    asked = changed = 0
    for prev, cur in zip(all_entries, all_entries[1:]):
        event = events_by_time.get(cur["timestamp"])
        if not (event and event.get("source") in LLM_SOURCES and _in_window(cur["timestamp"], window)):
            continue
        before, request = prev.get("applied"), cur.get("requested")
        if not before or not request:
            continue
        asked += 1
        if any(abs(float(request[k]) - float(before[k])) > 1e-6 for k in ("heating_c", "cooling_c")):
            changed += 1
    return _pct(changed, asked)


def decision_metrics(run_dir, interval_min: float, window_start=None, window_days=None) -> dict:
    """Decision-level metrics from decisions.jsonl and agent_events.jsonl.

    Decisions are the rows of decisions.jsonl; each is joined to its event on
    timestamp == sim_datetime. Only decisions inside the metric window count
    (see resolve_window); without a known window length all of them do. Token
    and latency figures cover decisions that made at least one LLM call
    (fallbacks without a call have zero usage). The outcome_*_pct shares and
    invalid_output_rate_pct are over all decisions; intervention_rate_pct is
    over the LLM-sourced ones only.
    """
    run_dir = Path(run_dir)
    window = resolve_window(run_dir, window_start, window_days)
    all_entries = _read_jsonl(run_dir / "decisions.jsonl")
    entries = [d for d in all_entries if _in_window(d["timestamp"], window)]
    events = [
        e for e in _read_jsonl(run_dir / "agent_events.jsonl") if "sim_datetime" in e and _in_window(e["sim_datetime"], window)
    ]
    by_time = {e["sim_datetime"]: e for e in events}
    pairs = [(d, by_time.get(d["timestamp"])) for d in entries]
    n = len(entries)
    entry_times = {d["timestamp"] for d in entries}

    models = sorted({e.get("model") for e in events if e.get("model")})
    sourced = [(d, e) for d, e in pairs if e and e.get("source") in LLM_SOURCES]
    intervened = [d for d, _ in sourced if d.get("rule_ids")]
    rule_counts = dict.fromkeys(GUARDRAIL_RULES, 0)
    for d in intervened:
        for rule in set(d["rule_ids"]):
            rule_counts[rule] = rule_counts.get(rule, 0) + 1

    # The no-guardrail arm logs the rules that would have fired; they stand in
    # for rule_ids in the outcome shares.
    shadow_arm = any("shadow_rule_ids" in d for d in entries)
    outcomes = [decision_outcome(d, e, shadow=shadow_arm) for d, e in pairs]
    called = [e for e in events if e.get("llm_calls", 0) > 0]
    invalid = [e for e in called if e.get("parse_error") or e.get("native_error_kind")]
    kinds = {}
    for e in called:
        if e.get("native_error_kind"):
            kinds[e["native_error_kind"]] = kinds.get(e["native_error_kind"], 0) + 1

    l1 = sum(1 for e in events if e.get("repair_used"))
    l2 = sum(1 for e in events if e.get("source") in RUNNER_FALLBACK_SOURCES)
    l3 = sum(1 for d in entries if d.get("decision_source") == "deadline_fallback")
    switched = sum(1 for e in events if e.get("source") == "structured-after-native-failure")

    faults = [f for f in _read_jsonl(run_dir / "faults.jsonl") if _in_window(f["sim_datetime"], window)]
    injected = {}
    for f in faults:
        injected[f["sim_datetime"]] = injected.get(f["sim_datetime"], 0.0) + f["injected_s"]
    warm = [e["latency_s"] for e in events[1:] if e.get("llm_calls", 0) > 0]
    warm_net = [e["latency_s"] - injected.get(e["sim_datetime"], 0.0) for e in events[1:] if e.get("llm_calls", 0) > 0]
    calls = [c for e in events for c in e.get("calls") or []]
    warm_calls = calls[1:]
    prompt_tokens = [e["usage"]["prompt_eval_count"] for e in called]
    out_tokens = [e["usage"]["eval_count"] for e in called]

    taxonomy = dict.fromkeys(
        ("out_of_range", "rate_clipped", "hallucinated_state", "malformed_call", "ignored_goal", "timeout", "contradictory"), 0
    )
    for d, e in pairs:
        for name in classify_failures(d, e, bool(d.get("occupied"))):
            taxonomy[name] += 1

    out = {
        "model": models[0] if len(models) == 1 else (models or None),
        "fake_run": "fake" in models,
        "decisions": n,
        "events": len(events),
        "decisions_without_event": sum(1 for _, e in pairs if e is None),
        "events_without_decision": sum(1 for e in events if e["sim_datetime"] not in entry_times),
        "llm_sourced_decisions": len(sourced),
        "intervention_rate_pct": _pct(len(intervened), len(sourced)),
        "rule_counts": rule_counts,
        "llm_call_decisions": len(called),
        "invalid_output_rate_pct": _pct(len(invalid), n),
        **{f"outcome_{k}_pct": _pct(outcomes.count(k), n) for k in OUTCOMES},
        "native_error_kinds": kinds,
        "schema_rejected_decisions": sum(1 for e in events if e.get("schema_rejected")),
        "own_change_pct": own_change_pct(all_entries, by_time, window),
        "autonomy_rate_pct": _pct(sum(1 for d, e in pairs if is_autonomous(d, e)), n),
        "fallbacks": {"l1_repair": l1, "l2_runner": l2, "l3_deadline": l3, "native_to_structured": switched},
        "time_in_fallback_min": (l2 + l3) * interval_min,
        "late_submits": sum(1 for e in events if e.get("late")),
        "latency_cold_s": events[0]["latency_s"] if events else float("nan"),
        "latency_p50_s": percentile(warm, 50),
        "latency_p95_s": percentile(warm, 95),
        "latency_p99_s": percentile(warm, 99),
        "latency_net_p50_s": percentile(warm_net, 50),
        "latency_net_p95_s": percentile(warm_net, 95),
        "call_latency_cold_s": calls[0]["latency_s"] if calls else float("nan"),
        "call_latency_p50_s": percentile([c["latency_s"] for c in warm_calls], 50),
        "call_latency_p95_s": percentile([c["latency_s"] for c in warm_calls], 95),
        "call_prompt_eval_p50_s": percentile([c["prompt_eval_duration"] / 1e9 for c in warm_calls], 50),
        "call_eval_p50_s": percentile([c["eval_duration"] / 1e9 for c in warm_calls], 50),
        "prefill_tokens_per_s_p50": _or_none(percentile(
            [c["prompt_eval_count"] / (c["prompt_eval_duration"] / 1e9) for c in warm_calls if c["prompt_eval_duration"] > 0], 50
        )),
        "generation_tokens_per_s_p50": _or_none(percentile(
            [c["eval_count"] / (c["eval_duration"] / 1e9) for c in warm_calls if c.get("eval_duration", 0) > 0 and "eval_count" in c], 50
        )),
        "calls_per_decision_mean": len(calls) / len(called) if called else float("nan"),
        "truncated_decisions": sum(1 for e in events if e.get("truncated")),
        "think_chars_total": sum(e.get("think_chars", 0) for e in events),
        "prompt_tokens_mean": sum(prompt_tokens) / len(prompt_tokens) if prompt_tokens else float("nan"),
        "completion_tokens_mean": sum(out_tokens) / len(out_tokens) if out_tokens else float("nan"),
        "ctx_overflow_decisions": sum(1 for e in events if e.get("ctx_overflow")),
        "failures_per_1000": {k: 1000.0 * v / n if n else 0.0 for k, v in taxonomy.items()},
        "fault_events": len(faults),
        "fault_counts": {k: sum(1 for f in faults if f["kind"] == k) for k in FAULT_KINDS},
        "injected_s_total": sum(f["injected_s"] for f in faults),
    }
    if shadow_arm:
        shadow = [d for d, _ in sourced if d.get("shadow_rule_ids")]
        out["shadow_intervention_rate_pct"] = _pct(len(shadow), len(sourced))
        out["shadow_autonomy_rate_pct"] = _pct(sum(1 for d, e in pairs if is_autonomous(d, e, shadow=True)), n)
    return out


def paper_summary(
    run_dir,
    bands: dict,
    peak_threshold_kw: float | None,
    warmup_hours: float = 2.0,
    window_start=None,
    window_days=None,
) -> dict:
    """summarize_run plus the seasonal comfort metrics, warm-up-aware peak
    metrics and (when the run has an event log) the decision metrics, all over
    one fixed window of window_days from window_start (defaults: midnight of
    the first decision, period_days from run_config.json)."""
    run_dir = Path(run_dir)
    window = resolve_window(run_dir, window_start, window_days)
    rows = rows_in_window(load_telemetry(run_dir / "telemetry.csv"), window)
    decisions = [d for d in _read_jsonl(run_dir / "decisions.jsonl") if _in_window(d["timestamp"], window)]
    summary = summarize_run(run_dir, window=window)
    summary.update(
        window_start=window[0].isoformat() if window[0] else None,
        window_end=window[1].isoformat() if window[1] else None,
        n_decisions=len(decisions),
        first_timestep=rows[0]["timestamp"] if rows else None,
        last_timestep=rows[-1]["timestamp"] if rows else None,
        warmup_s=read_run_config(run_dir).get("warmup_s"),
    )
    im = interval_minutes(rows) if rows else DEFAULT_INTERVAL_MINUTES
    summary.update(
        comfort_kelvin_hours=comfort_kelvin_hours(rows, bands, im),
        discomfort_zone_hours=discomfort_zone_hours(rows, bands, im),
        ppd_exceedance_zone_hours=ppd_exceedance_zone_hours(rows, im),
        **peak_metrics(rows, im, peak_threshold_kw, warmup_hours),
    )
    if (run_dir / "agent_events.jsonl").exists():
        decision_interval = next((d["decision_interval_min"] for d in decisions), im)
        days = (window[1] - window[0]).total_seconds() / 86400.0 if window[0] else None
        summary["decisions"] = decision_metrics(run_dir, decision_interval, window[0], days)
    return summary
