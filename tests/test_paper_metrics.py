import json
import math

import pytest

from abms import metrics
from abms.metrics import (
    classify_failures,
    comfort_kelvin_hours,
    decision_metrics,
    decision_outcome,
    discomfort_zone_hours,
    is_autonomous,
    peak_metrics,
    percentile,
    ppd,
    ppd_exceedance_zone_hours,
    seasonal_band,
)
from abms.telemetry import ZONE_NAMES

BANDS = {
    "winter": {"min_c": 20.0, "max_c": 23.5},
    "summer": {"min_c": 23.0, "max_c": 26.0},
    "summer_months": [6, 7, 8, 9],
}


def row(ts, temps=None, occupants=None, kwh=0.0, gas=0.0):
    r = {"timestamp": ts, "run_id": "t", "mode": "mcp"}
    for i, z in enumerate(ZONE_NAMES):
        r[f"zone_temp_c_{z}"] = (temps or [21.0] * 5)[i]
        r[f"zone_occupant_count_{z}"] = (occupants or [0] * 5)[i]
    r["hvac_electricity_interval_kwh"] = kwh
    r["hvac_gas_interval_kwh"] = gas
    return r


def test_seasonal_band():
    assert seasonal_band(1, BANDS) == (20.0, 23.5)
    assert seasonal_band(6, BANDS) == (23.0, 26.0)
    assert seasonal_band(10, BANDS) == (20.0, 23.5)


def test_comfort_kelvin_and_discomfort_hours():
    # Zone 1 is 2 K cold, zone 2 is 1 K hot, zone 3 is in band; zone 4 is empty and cold.
    rows = [row("2020-01-14T10:00:00", [18.0, 24.5, 21.0, 10.0, 21.0], [1, 1, 1, 0, 0])] * 4
    assert comfort_kelvin_hours(rows, BANDS, 15) == pytest.approx(3.0)
    assert discomfort_zone_hours(rows, BANDS, 15) == pytest.approx(2.0)


def test_summer_band_is_used_in_july():
    rows = [row("2020-07-14T10:00:00", [22.0] + [24.0] * 4, [1] * 5)] * 4
    assert comfort_kelvin_hours(rows, BANDS, 60) == pytest.approx(4.0)
    assert discomfort_zone_hours(rows, BANDS, 60) == pytest.approx(4.0)


def test_ppd_anchors():
    assert ppd(0.0) == pytest.approx(5.0)
    assert ppd(0.5) == pytest.approx(10.2, abs=0.1)
    assert ppd(-1.0) == pytest.approx(26.1, abs=0.1)
    assert ppd(1.0) == ppd(-1.0)


def test_ppd_exceedance_counts_only_occupied_hot_and_cold_zones():
    # 16 C in January is far past PPD 20; 21 C in January is comfortable (clo 1.0).
    rows = [row("2020-01-14T10:00:00", [16.0, 21.0, 16.0, 16.0, 21.0], [1, 1, 0, 0, 1])] * 2
    assert ppd_exceedance_zone_hours(rows, 30) == pytest.approx(1.0)


def test_percentile():
    xs = [1.0, 2.0, 3.0, 4.0, 5.0]
    assert percentile(xs, 50) == 3.0
    assert percentile(xs, 100) == 5.0
    assert percentile(xs, 95) == pytest.approx(4.8)
    assert percentile([7.0], 99) == 7.0
    assert math.isnan(percentile([], 50))


def test_peak_metrics_skip_warmup():
    # 15-min rows; the first 8 (2 h) carry a 20 kW spike that must be ignored.
    rows = [row(f"2020-01-14T00:{i:02d}:00", kwh=5.0) for i in range(0, 8)]
    rows += [row("2020-01-14T02:00:00", kwh=1.0), row("2020-01-14T02:15:00", kwh=3.0), row("2020-01-14T02:30:00", kwh=0.5)]
    out = peak_metrics(rows, 15, threshold_kw=8.0, warmup_hours=2.0)
    assert out["peak_demand_kw"] == pytest.approx(12.0)
    assert out["peak_demand_at"] == "2020-01-14T02:15:00"
    assert out["time_above_threshold_min"] == 15
    assert out["peak_exceedance_kwh"] == pytest.approx(4.0 * 0.25)
    assert out["pct_intervals_above_threshold"] == pytest.approx(100.0 / 3)


def test_peak_metrics_short_run_is_all_warmup():
    out = peak_metrics([row("2020-01-14T00:15:00", kwh=9.0)], 15, threshold_kw=1.0)
    assert out["peak_demand_kw"] == 0.0 and out["time_above_threshold_min"] == 0


# ---- autonomy, taxonomy and decision metrics on synthetic logs ----


def entry(ts="2020-01-14T09:00:00", rules=(), source="client", occupied=True, reasoning="ok"):
    return {
        "timestamp": ts,
        "occupied": occupied,
        "rule_ids": list(rules),
        "decision_source": source,
        "reasoning": reasoning,
        "decision_interval_min": 60,
    }


def event(ts="2020-01-14T09:00:00", **kw):
    e = {
        "sim_datetime": ts,
        "model": "qwen2.5:3b-instruct",
        "source": "llm",
        "latency_s": 2.0,
        "llm_calls": 1,
        "repair_used": False,
        "parse_error": None,
        "native_error_kind": None,
        "usage": {"prompt_eval_count": 1000, "eval_count": 30, "total_duration": 5, "load_duration": 1},
        "ctx_overflow": False,
        "schema_rejected": False,
        "write_accepted": True,
        "late": False,
    }
    e.update(kw)
    return e


ZERO_USAGE = {"prompt_eval_count": 0, "eval_count": 0, "total_duration": 0, "load_duration": 0}


def test_clean_decision_is_autonomous():
    assert is_autonomous(entry(), event())
    assert is_autonomous(entry(), event(source="llm-native"))


@pytest.mark.parametrize(
    "e_kw,d_kw",
    [
        ({"repair_used": True, "parse_error": "bad json"}, {}),
        ({"repair_used": True}, {}),
        ({}, {"rules": ["max_step"]}),
        ({"source": "fallback-malformed-output", "parse_error": "x"}, {}),
        ({"source": "fallback-ollama-unavailable", "llm_calls": 0, "usage": ZERO_USAGE}, {}),
        ({"source": "skipped-read-failure", "llm_calls": 0, "usage": ZERO_USAGE, "write_accepted": None}, {"source": "deadline_fallback"}),
        ({"source": "structured-after-native-failure", "native_error_kind": "no_tool_call"}, {}),
        ({"late": True, "write_accepted": False}, {}),
        ({"schema_rejected": True}, {}),
        ({}, {"source": "deadline_fallback"}),
    ],
)
def test_non_autonomous_cases(e_kw, d_kw):
    assert not is_autonomous(entry(**d_kw), event(**e_kw))


def test_missing_event_or_entry_is_not_autonomous():
    assert not is_autonomous(entry(), None)
    assert not is_autonomous(None, event())


def test_shadow_autonomy_uses_shadow_rules():
    d = entry()
    d["shadow_rule_ids"] = ["bounds"]
    assert is_autonomous(d, event())
    assert not is_autonomous(d, event(), shadow=True)


def test_classify_failures_rules_only_count_for_llm_decisions():
    d = entry(rules=["bounds", "max_step", "deadband", "occupied_floor"])
    assert classify_failures(d, event(), True) == {"out_of_range", "rate_clipped", "contradictory", "ignored_goal"}
    sub = event(source="fallback-malformed-output", parse_error="x")
    assert classify_failures(d, sub, True) == {"malformed_call"}


def test_classify_hallucinated_state():
    assert "hallucinated_state" in classify_failures(entry(reasoning="SPACE9-1 is cold"), event(), True)
    assert "hallucinated_state" not in classify_failures(entry(reasoning="SPACE3-1 is cold"), event(), True)
    assert "hallucinated_state" in classify_failures(entry(reasoning="building is unoccupied"), event(), True)
    assert "hallucinated_state" in classify_failures(entry(reasoning="the building is occupied"), event(), False)
    assert "hallucinated_state" not in classify_failures(entry(reasoning="relax when occupied"), event(), False)
    assert "hallucinated_state" not in classify_failures(entry(reasoning="building is occupied"), event(), True)


def test_hallucination_heuristic_ignores_negation_and_band_names():
    no_zones = "No zones are occupied, and the setpoints are within the occupied comfort band."
    assert "hallucinated_state" not in classify_failures(entry(reasoning=no_zones), event(), False)
    assert "hallucinated_state" in classify_failures(entry(reasoning=no_zones), event(), True)
    assert "hallucinated_state" in classify_failures(entry(reasoning="The zones are occupied now"), event(), False)
    assert "hallucinated_state" not in classify_failures(entry(reasoning="Deep unoccupied setback"), event(), True)


def test_classify_timeout_and_skipped_read():
    skipped = event(source="skipped-read-failure", llm_calls=0, parse_error="read failed", usage=ZERO_USAGE)
    assert classify_failures(entry(source="deadline_fallback"), skipped, True) == {"timeout"}
    slow = event(source="fallback-ollama-unavailable", llm_calls=0, usage=ZERO_USAGE)
    d = entry(reasoning="[fallback-ollama-unavailable] Ollama request failed: timed out")
    assert "timeout" in classify_failures(d, slow, True)
    d = entry(reasoning="[fallback-ollama-unavailable] could not reach Ollama: refused")
    assert "timeout" not in classify_failures(d, slow, True)


def write_run(tmp_path, pairs):
    (tmp_path / "decisions.jsonl").write_text("".join(json.dumps(d) + "\n" for d, _ in pairs))
    (tmp_path / "agent_events.jsonl").write_text("".join(json.dumps(e) + "\n" for _, e in pairs if e))
    return tmp_path


def sample_run(tmp_path):
    t = lambda h: f"2020-01-14T{h:02d}:00:00"  # noqa: E731
    skipped = event(t(5), source="skipped-read-failure", llm_calls=0, usage=ZERO_USAGE, parse_error="read", write_accepted=None)
    pairs = [
        (entry(t(0)), event(t(0), latency_s=10.0)),  # cold start
        (entry(t(1)), event(t(1), latency_s=2.0)),
        (entry(t(2), rules=["max_step"]), event(t(2), latency_s=4.0)),
        (entry(t(3)), event(t(3), repair_used=True, parse_error="bad json", latency_s=6.0, llm_calls=2)),
        (entry(t(4), reasoning="[fallback-malformed-output] x"), event(t(4), source="fallback-malformed-output", parse_error="x", latency_s=3.0)),
        (entry(t(5), source="deadline_fallback"), skipped),
        (entry(t(6)), event(t(6), source="fallback-ollama-unavailable", llm_calls=0, usage=ZERO_USAGE, latency_s=0.1)),
        (entry(t(7)), event(t(7), source="llm", late=True, write_accepted=False)),
    ]
    return write_run(tmp_path, pairs)


def test_decision_metrics_counts(tmp_path):
    m = decision_metrics(sample_run(tmp_path), 60)
    assert m["decisions"] == 8 and m["events"] == 8
    assert m["decisions_without_event"] == 0 and m["events_without_decision"] == 0
    assert m["model"] == "qwen2.5:3b-instruct" and not m["fake_run"]
    # LLM-sourced: t0, t1, t2, t3, t7.
    assert m["llm_sourced_decisions"] == 5
    assert m["intervention_rate_pct"] == pytest.approx(20.0)
    assert m["rule_counts"]["max_step"] == 1
    # Only t0 and t1 are clean (t7 is late).
    assert m["autonomy_rate_pct"] == pytest.approx(25.0)
    assert m["fallbacks"] == {"l1_repair": 1, "l2_runner": 2, "l3_deadline": 1, "native_to_structured": 0}
    assert m["time_in_fallback_min"] == 180
    assert m["late_submits"] == 1
    assert m["failures_per_1000"]["rate_clipped"] == pytest.approx(125.0)
    assert m["failures_per_1000"]["timeout"] == pytest.approx(125.0)
    assert m["failures_per_1000"]["malformed_call"] == pytest.approx(250.0)


def test_own_change_compares_request_with_previous_applied(tmp_path):
    t = lambda h: f"2020-01-14T{h:02d}:00:00"  # noqa: E731

    def step(h, req, app, **kw):
        d = entry(t(h))
        d.update(requested={"heating_c": req[0], "cooling_c": req[1]}, applied={"heating_c": app[0], "cooling_c": app[1]})
        return d, event(t(h), **kw)

    pairs = [
        step(0, (12.8, 40.0), (12.8, 30.0)),  # first decision: no earlier pair, left out
        step(1, (12.8, 30.0), (12.8, 30.0)),  # repeats what was applied after the clamp
        step(2, (21.0, 30.0), (21.0, 30.0)),  # own change
        step(3, (21.0, 30.0), (21.0, 30.0)),  # repeat
        step(4, (19.0, 30.0), (20.0, 30.0)),  # own change, then clamped
        step(5, (20.0, 30.0), (20.0, 30.0), source="fallback-malformed-output"),  # not model-sourced
    ]
    run = write_run(tmp_path, pairs)
    assert decision_metrics(run, 60)["own_change_pct"] == pytest.approx(100.0 * 2 / 4)


def test_own_change_is_zero_without_pairs(tmp_path):
    assert decision_metrics(sample_run(tmp_path), 60)["own_change_pct"] == 0.0


def test_invalid_output_rate_uses_llm_call_decisions(tmp_path):
    m = decision_metrics(sample_run(tmp_path), 60)
    # Called: t0-t4, t7 (6 decisions); invalid: t3 and t4, over all 8 decisions.
    assert m["llm_call_decisions"] == 6
    assert m["invalid_output_rate_pct"] == pytest.approx(100.0 * 2 / 8)


def test_latency_is_warm_and_excludes_first_and_callless(tmp_path):
    m = decision_metrics(sample_run(tmp_path), 60)
    assert m["latency_cold_s"] == 10.0
    # Warm LLM-call latencies: 2, 4, 6, 3 and t7's 2.0.
    assert m["latency_p50_s"] == pytest.approx(3.0)
    assert m["latency_p95_s"] == pytest.approx(percentile([2.0, 4.0, 6.0, 3.0, 2.0], 95))


def test_fallback_decisions_have_zero_usage_and_means_skip_them(tmp_path):
    run = sample_run(tmp_path)
    events = [json.loads(line) for line in (run / "agent_events.jsonl").read_text().splitlines()]
    for e in events:
        if e["llm_calls"] == 0:
            assert e["usage"] == ZERO_USAGE
    m = decision_metrics(run, 60)
    assert m["prompt_tokens_mean"] == pytest.approx(1000.0)
    assert m["completion_tokens_mean"] == pytest.approx(30.0)


def test_fake_run_is_flagged(tmp_path):
    run = write_run(tmp_path, [(entry(), event(model="fake"))])
    m = decision_metrics(run, 60)
    assert m["fake_run"] is True and m["model"] == "fake"


def test_unjoined_logs_are_reported(tmp_path):
    run = write_run(tmp_path, [(entry("2020-01-14T01:00:00"), None), (entry("2020-01-14T02:00:00"), event("2020-01-14T03:00:00"))])
    m = decision_metrics(run, 60)
    assert m["decisions_without_event"] == 2 and m["events_without_decision"] == 1
    assert m["autonomy_rate_pct"] == 0.0


def test_shadow_metrics_appear_only_with_shadow_field(tmp_path):
    d = entry()
    d["shadow_rule_ids"] = ["bounds"]
    m = decision_metrics(write_run(tmp_path, [(d, event())]), 60)
    assert m["shadow_intervention_rate_pct"] == 100.0 and m["shadow_autonomy_rate_pct"] == 0.0


def test_no_shadow_metrics_without_shadow_field(tmp_path):
    assert "shadow_intervention_rate_pct" not in decision_metrics(sample_run(tmp_path), 60)


def test_paper_summary_without_events(tmp_path):
    import csv

    from abms.telemetry import FIELDNAMES

    with open(tmp_path / "telemetry.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        w.writeheader()
        for i in range(12):
            minutes = 15 * (i + 1)
            r = row(f"2020-01-14T{minutes // 60:02d}:{minutes % 60:02d}:00", [19.0] * 5, [1] * 5, kwh=1.0)
            w.writerow({k: r.get(k, 0.0) for k in FIELDNAMES})
    s = metrics.paper_summary(tmp_path, BANDS, peak_threshold_kw=2.0)
    assert "decisions" not in s
    assert s["comfort_kelvin_hours"] > 0
    assert s["peak_warmup_hours"] == 2.0
    assert all(math.isfinite(v) for v in (s["comfort_kelvin_hours"], s["discomfort_zone_hours"], s["ppd_exceedance_zone_hours"]))


# ---- outcome breakdown ----


def test_outcome_shares_sum_to_100_over_all_decisions(tmp_path):
    m = decision_metrics(sample_run(tmp_path), 60)
    shares = {k: m[f"outcome_{k}_pct"] for k in ("autonomous", "repaired", "guardrail_modified", "fallback")}
    assert sum(shares.values()) == pytest.approx(100.0)
    # t0, t1 autonomous; t2 guardrail; t3 repaired; t4-t7 fallback (malformed, skipped, unavailable, late).
    assert shares == {"autonomous": 25.0, "guardrail_modified": 12.5, "repaired": 12.5, "fallback": 50.0}
    assert m["outcome_autonomous_pct"] == m["autonomy_rate_pct"]


@pytest.mark.parametrize("shadow", [False, True])
def test_outcome_is_autonomous_exactly_when_is_autonomous(shadow):
    entries = [entry(), entry(rules=["bounds"]), entry(source="deadline_fallback"), entry(source=None)]
    if shadow:
        for e in entries:
            e["shadow_rule_ids"] = list(e["rule_ids"])
    events = [
        event(),
        event(source="llm-native"),
        event(source="structured-after-native-failure"),
        event(repair_used=True),
        event(parse_error="x"),
        event(truncated=True),
        event(native_error_kind="no_tool_call"),
        event(source="fallback-malformed-output"),
        event(source="skipped-read-failure"),
        event(schema_rejected=True),
        event(late=True),
        event(write_accepted=False),
        event(write_accepted=None),
        None,
    ]
    for d in entries + [None]:
        for ev in events:
            assert (decision_outcome(d, ev, shadow) == "autonomous") == is_autonomous(d, ev, shadow)


def test_outcome_precedence():
    guarded = entry(rules=["max_step"])
    assert decision_outcome(guarded, event(repair_used=True)) == "guardrail_modified"
    assert decision_outcome(guarded, event(late=True)) == "fallback"
    assert decision_outcome(entry(), event(source="structured-after-native-failure")) == "repaired"


# ---- fixed metric window ----


def write_telemetry(run, stamps):
    import csv

    from abms.telemetry import FIELDNAMES

    with open(run / "telemetry.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        w.writeheader()
        for ts in stamps:
            r = row(ts, [21.0] * 5, [1] * 5, kwh=1.0)
            w.writerow({k: r.get(k, 0.0) for k in FIELDNAMES})


def hourly_run(tmp_path, hours, window_days=1):
    """Hourly decisions/events and 15-min telemetry (stamped at interval end) for `hours` hours."""
    from datetime import datetime, timedelta

    t0 = datetime(2020, 1, 14)
    pairs = [(entry((t0 + timedelta(hours=h, minutes=15)).isoformat()), event((t0 + timedelta(hours=h, minutes=15)).isoformat())) for h in range(hours)]
    write_run(tmp_path, pairs)
    write_telemetry(tmp_path, [(t0 + timedelta(minutes=15 * (k + 1))).isoformat() for k in range(4 * hours)])
    (tmp_path / "run_config.json").write_text(json.dumps({"period_days": window_days}))
    return tmp_path


def test_window_cuts_runner_overrun(tmp_path):
    run = hourly_run(tmp_path, 26)  # the runner took two decisions too many
    s = metrics.paper_summary(run, BANDS, None)
    assert s["n_decisions"] == 24 and s["decisions"]["decisions"] == 24
    assert s["window_start"] == "2020-01-14T00:00:00" and s["window_end"] == "2020-01-15T00:00:00"
    assert s["first_timestep"] == "2020-01-14T00:15:00" and s["last_timestep"] == "2020-01-15T00:00:00"
    assert s["zone_timesteps"] == 96


def test_window_equal_across_arms_with_and_without_events(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = hourly_run(tmp_path / "a", 24)
    b = hourly_run(tmp_path / "b", 26)
    (b / "agent_events.jsonl").unlink()
    sa, sb = metrics.paper_summary(a, BANDS, None), metrics.paper_summary(b, BANDS, None)
    for key in ("window_start", "window_end", "n_decisions", "first_timestep", "last_timestep", "zone_timesteps"):
        assert sa[key] == sb[key]


def test_explicit_window_arguments_win(tmp_path):
    run = hourly_run(tmp_path, 26)
    s = metrics.paper_summary(run, BANDS, None, window_start="2020-01-14T12:00:00", window_days=0.5)
    assert s["n_decisions"] == 12 and s["window_end"] == "2020-01-15T00:00:00"


def test_no_window_length_keeps_everything(tmp_path):
    run = hourly_run(tmp_path, 26)
    (run / "run_config.json").unlink()
    s = metrics.paper_summary(run, BANDS, None)
    assert s["n_decisions"] == 26 and s["window_start"] is None


# ---- per-call latency ----


def test_per_call_latency_cold_and_warm(tmp_path):
    def call(lat, pe=2e9, ev=1e9):
        return {"latency_s": lat, "prompt_eval_count": 1000, "prompt_eval_duration": int(pe), "eval_count": 50, "eval_duration": int(ev)}

    pairs = [
        (entry("2020-01-14T00:00:00"), event("2020-01-14T00:00:00", latency_s=20.0, llm_calls=2, calls=[call(14.4), call(5.0)])),
        (entry("2020-01-14T01:00:00"), event("2020-01-14T01:00:00", latency_s=8.0, calls=[call(8.0)])),
        (entry("2020-01-14T02:00:00"), event("2020-01-14T02:00:00", latency_s=10.0, calls=[call(10.0)])),
    ]
    m = decision_metrics(write_run(tmp_path, pairs), 60)
    assert m["call_latency_cold_s"] == 14.4
    assert m["call_latency_p50_s"] == pytest.approx(8.0)  # warm: 5, 8, 10
    assert m["call_prompt_eval_p50_s"] == pytest.approx(2.0)
    assert m["calls_per_decision_mean"] == pytest.approx(4 / 3)
    assert m["prefill_tokens_per_s_p50"] == pytest.approx(500.0)  # 1000 tokens in 2 s
    assert m["generation_tokens_per_s_p50"] == pytest.approx(50.0)  # 50 tokens in 1 s


def test_throughput_is_nan_without_calls_and_unload_record_is_ignored(tmp_path):
    run = sample_run(tmp_path)
    with (run / "agent_events.jsonl").open("a") as f:
        f.write(json.dumps({"event": "unload", "models": ["m"], "failed": []}) + "\n")
    m = decision_metrics(run, 60)
    assert m["prefill_tokens_per_s_p50"] is None and m["generation_tokens_per_s_p50"] is None


def test_events_without_call_log_give_nan_not_errors(tmp_path):
    m = decision_metrics(sample_run(tmp_path), 60)
    assert math.isnan(m["call_latency_cold_s"]) and math.isnan(m["call_latency_p50_s"])


def test_truncated_counts_as_malformed_and_repaired(tmp_path):
    e = event(truncated=True)
    assert "malformed_call" in classify_failures(entry(), e, True)
    assert decision_outcome(entry(), e) == "repaired" and not is_autonomous(entry(), e)
    m = decision_metrics(write_run(tmp_path, [(entry(), e)]), 60)
    assert m["truncated_decisions"] == 1 and m["outcome_repaired_pct"] == 100.0
