"""One simulated day through the MCP loop with the fake LLM on Sinergym.

Needs EnergyPlus 25.1 and Sinergym, so it is marked energyplus and left out
of CI. Run it with EPLUS_PATH and ENERGYPLUS_DIR pointing at the 25.1 install
and PYTHONPATH=src:$EPLUS_PATH.
"""

import gzip
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

from abms import config, metrics

REPO_ROOT = Path(__file__).resolve().parents[1]

EVENT_KEYS = {
    "sim_datetime", "model", "source", "latency_s", "llm_calls", "repair_used", "parse_error",
    "native_error_kind", "usage", "ctx_overflow", "schema_rejected", "write_accepted", "late",
    "calls", "think_chars", "truncated",
}
DECISION_KEYS = {"timestamp", "decision_source", "rule_ids", "decision_interval_min", "applied", "guardrail_notes"}


def finite(obj) -> bool:
    if isinstance(obj, dict):
        return all(finite(v) for v in obj.values())
    if isinstance(obj, (int, float)):
        return math.isfinite(obj)
    return True


@pytest.mark.energyplus
def test_one_day_fake_run(tmp_path):
    eplus = os.environ.get("EPLUS_PATH")
    if not eplus:
        pytest.skip("EPLUS_PATH not set")
    env = {**os.environ, "ENERGYPLUS_DIR": eplus, "PYTHONPATH": f"{REPO_ROOT / 'src'}:{eplus}"}
    out = tmp_path / "run"
    cmd = [
        sys.executable, "-m", "abms.agent_runner", "--plant", "sinergym", "--climate", "mixed",
        "--season", "winter", "--seed", "0", "--period-days", "1", "--fake-llm",
        "--output-dir", str(out), "--timeout-s", "30",
    ]
    subprocess.run(cmd, env=env, cwd=tmp_path, check=True, timeout=600)

    for name in ("telemetry.csv", "decisions.jsonl", "agent_events.jsonl", "prompts.jsonl.gz"):
        assert (out / name).stat().st_size > 0, name

    records = [json.loads(line) for line in (out / "agent_events.jsonl").read_text().splitlines()]
    events = [r for r in records if "event" not in r]
    assert [r for r in records if "event" in r] == [{"event": "unload", "models": [], "failed": []}]
    decisions = [json.loads(line) for line in (out / "decisions.jsonl").read_text().splitlines()]
    assert all(set(e) == EVENT_KEYS for e in events)
    assert all(DECISION_KEYS <= set(d) for d in decisions)
    assert {e["model"] for e in events} == {"fake"}
    assert len(gzip.open(out / "prompts.jsonl.gz", "rt").read().splitlines()) == len(events)

    cfg = config.load()["paper"]
    summary = metrics.paper_summary(out, cfg["comfort_bands"], cfg["peak_demand_kw_threshold_by_climate"]["mixed"])
    assert finite(summary)
    assert summary["decisions"]["fake_run"] is True
    assert summary["decisions"]["decisions_without_event"] == 0


@pytest.mark.energyplus
def test_rulebased_and_fake_llm_report_the_same_window(tmp_path):
    eplus = os.environ.get("EPLUS_PATH")
    if not eplus:
        pytest.skip("EPLUS_PATH not set")
    env = {**os.environ, "ENERGYPLUS_DIR": eplus, "PYTHONPATH": f"{REPO_ROOT / 'src'}:{eplus}"}
    paper = config.load()["paper"]
    one_day = [1, 14, 1, 14]
    script = (
        "import sys; from pathlib import Path; from abms import orchestrator; "
        "from abms.controllers.rulebased import RuleBasedController; "
        "from abms.sinergym_plant import runperiod_for_window; "
        "orchestrator.run_single('rulebased', Path(sys.argv[1]), 'rb', plant='sinergym', "
        "controller=RuleBasedController(), decision_interval_minutes=60, "
        f"env_id={paper['climates']['mixed']!r}, seed=0, runperiod=runperiod_for_window({one_day}))"
    )
    subprocess.run([sys.executable, "-c", script, str(tmp_path / "rb")], env=env, cwd=tmp_path, check=True, timeout=600)
    cmd = [
        sys.executable, "-m", "abms.agent_runner", "--plant", "sinergym", "--climate", "mixed",
        "--season", "winter", "--seed", "0", "--period-days", "1", "--fake-llm",
        "--output-dir", str(tmp_path / "fake"), "--timeout-s", "30",
    ]
    subprocess.run(cmd, env=env, cwd=tmp_path, check=True, timeout=600)

    thr = paper["peak_demand_kw_threshold_by_climate"]["mixed"]
    rb = metrics.paper_summary(tmp_path / "rb" / "rulebased", paper["comfort_bands"], thr)
    fk = metrics.paper_summary(tmp_path / "fake", paper["comfort_bands"], thr)
    for key in ("window_start", "window_end", "first_timestep", "last_timestep", "n_decisions", "zone_timesteps"):
        assert rb[key] == fk[key], key
    assert rb["n_decisions"] == 24
    assert fk["decisions"]["decisions"] == 24
    assert finite(fk)


def run_fake_with_faults(tmp_path, *flags):
    eplus = os.environ.get("EPLUS_PATH")
    if not eplus:
        pytest.skip("EPLUS_PATH not set")
    env = {**os.environ, "ENERGYPLUS_DIR": eplus, "PYTHONPATH": f"{REPO_ROOT / 'src'}:{eplus}"}
    out = tmp_path / "run"
    cmd = [
        sys.executable, "-m", "abms.agent_runner", "--plant", "sinergym", "--climate", "mixed",
        "--season", "winter", "--seed", "0", "--period-days", "1", "--fake-llm",
        "--output-dir", str(out), *flags,
    ]
    subprocess.run(cmd, env=env, cwd=tmp_path, check=True, timeout=900)
    cfg = config.load()["paper"]
    summary = metrics.paper_summary(out, cfg["comfort_bands"], cfg["peak_demand_kw_threshold_by_climate"]["mixed"])
    window = metrics.resolve_window(out)
    lines = lambda name: [json.loads(x) for x in (out / name).read_text().splitlines()]
    in_window = lambda rows, key: [r for r in rows if metrics._in_window(r[key], window)]
    return out, summary, in_window(lines("decisions.jsonl"), "timestamp"), in_window(lines("faults.jsonl"), "sim_datetime")


@pytest.mark.energyplus
def test_dropped_writes_fall_back_at_the_deadline(tmp_path):
    out, summary, decisions, faults = run_fake_with_faults(
        tmp_path, "--timeout-s", "5", "--fault-timeout-p", "0.5", "--fault-seed", "3"
    )
    dropped = {f["sim_datetime"] for f in faults if f["kind"] == "timeout"}
    fell_back = {d["timestamp"] for d in decisions if d["decision_source"] == "deadline_fallback"}
    assert dropped and dropped == fell_back
    # The wait is the deadline minus the few hundred ms the reads used.
    assert all(3.5 <= f["injected_s"] <= 5.5 for f in faults if f["kind"] == "timeout")
    d = summary["decisions"]
    assert d["fault_events"] == len(faults) and d["fault_counts"]["timeout"] == len(dropped)
    assert d["fallbacks"]["l3_deadline"] == len(dropped)
    assert d["outcome_fallback_pct"] == pytest.approx(100.0 * len(dropped) / 24)
    assert d["late_submits"] >= len(dropped)
    assert finite(summary)


@pytest.mark.energyplus
def test_latency_above_the_deadline_gives_late_writes(tmp_path):
    out, summary, decisions, faults = run_fake_with_faults(
        tmp_path, "--timeout-s", "5", "--fault-latency-s", "10"
    )
    d = summary["decisions"]
    # Every write misses its deadline. While the runner is stuck on one, the next
    # deadline can pass unseen: those decisions have no event but still fall back.
    assert d["late_submits"] > 0
    assert d["late_submits"] + d["decisions_without_event"] == 24
    assert d["fallbacks"]["l3_deadline"] == 24
    assert d["outcome_fallback_pct"] == pytest.approx(100.0)
    assert d["fault_counts"]["latency"] == d["late_submits"]
    assert d["injected_s_total"] == pytest.approx(10.0 * d["late_submits"])
    assert d["latency_net_p50_s"] < d["latency_p50_s"] - 8.0
    assert finite(summary)


def _fake_run(out: Path, days: int, tmp_path: Path) -> None:
    eplus = os.environ["EPLUS_PATH"]
    env = {**os.environ, "ENERGYPLUS_DIR": eplus, "PYTHONPATH": f"{REPO_ROOT / 'src'}:{eplus}"}
    cmd = [
        sys.executable, "-m", "abms.agent_runner", "--plant", "sinergym", "--climate", "mixed",
        "--season", "winter", "--seed", "0", "--period-days", str(days), "--fake-llm",
        "--output-dir", str(out), "--timeout-s", "30",
    ]
    subprocess.run(cmd, env=env, cwd=tmp_path, check=True, timeout=1800)


@pytest.mark.energyplus
def test_short_window_is_a_prefix_of_the_long_one(tmp_path):
    """A 3-day run and a 7-day run from the same start give the same prompts and
    the same telemetry over the first 3 days."""
    if not os.environ.get("EPLUS_PATH"):
        pytest.skip("EPLUS_PATH not set")
    short, long_ = tmp_path / "short", tmp_path / "long"
    _fake_run(short, 3, tmp_path)
    _fake_run(long_, 7, tmp_path)

    def prompts(run):
        return gzip.open(run / "prompts.jsonl.gz", "rt").read().splitlines()[:72]

    assert len(prompts(short)) == 72
    assert prompts(short) == prompts(long_)

    def window_rows(run):
        lines = (run / "telemetry.csv").read_text().splitlines()
        header, rows = lines[0], lines[1:]
        end = "1991-01-17T00:00:00"
        keep = [r for r in rows if r.split(",")[0] <= end]
        # run_id differs between runs by design; compare every other column
        cols = header.split(",")
        skip = cols.index("run_id")
        return [[c for i, c in enumerate(r.split(",")) if i != skip] for r in keep]

    a, b = window_rows(short), window_rows(long_)
    assert len(a) > 200 and a == b


@pytest.mark.energyplus
def test_built_env_keeps_the_registered_reward_parameters(tmp_path):
    from abms.sinergym_plant import make_env

    env = make_env("Eplus-5zone-mixed-continuous-stochastic-v1", (1, 1, 1991, 1, 2, 1991), tmp_path)
    try:
        reward = env.unwrapped.reward_fn
        assert (reward.W_energy, reward.lambda_energy, reward.lambda_temp) == (0.5, 1e-4, 1.0)
        assert reward.range_comfort_summer == (23.0, 26.0) and reward.range_comfort_winter == (20.0, 23.5)
    finally:
        env.close()
