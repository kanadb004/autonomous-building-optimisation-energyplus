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

    events = [json.loads(line) for line in (out / "agent_events.jsonl").read_text().splitlines()]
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
