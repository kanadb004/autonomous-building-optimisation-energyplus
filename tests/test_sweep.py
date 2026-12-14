"""Matrix expansion, sharding, resume and aggregation (no EnergyPlus), plus
one end-to-end quick sweep marked energyplus."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "paper"))

import aggregate  # noqa: E402
import sweep  # noqa: E402

MATRIX = sweep.load_matrix()


def counts(tier="A", **kw):
    cells = sweep.expand(MATRIX, tier, **kw)
    return Counter(c.study for c in cells), cells


def test_tier_a_runs_per_study():
    by_study, cells = counts()
    # S3 is 8, not 4.2's 9: raw runs at precision 1 only (D24).
    assert by_study == {"S0": 108, "S1": 126, "S2": 36, "S3": 48, "S4": 84, "S5": 28}
    assert len(cells) == len({c.cell_id for c in cells})


def test_tier_a_llm_decisions_match_plan():
    _, cells = counts()
    decisions = Counter()
    for c in cells:
        if c.kind == "llm":
            decisions[c.study] += c.days * 24
    assert decisions == {"S1": 21168, "S2": 6048, "S3": 3456, "S4": 6048, "S5": 2016}


def test_tier_b_adds_to_tier_a():
    by_study, cells = counts("B")
    ids_a = {c.cell_id for c in sweep.expand(MATRIX, "A")}
    assert ids_a < {c.cell_id for c in cells}
    assert by_study["S6"] == 12 and by_study["S0"] == 180 and by_study["S2"] == 210 and by_study["S3"] == 96


def test_s4_has_fourteen_conditions_on_qwen3_4b():
    _, cells = counts(studies=["S4"])
    assert {c.arm for c in cells}.__len__() == 14
    assert {c.subject for c in cells} == {"qwen3:4b"}
    assert sum(c.flags.get("no-fallback", False) is True for c in cells) == 5 * 6


def test_raw_cells_alone_carry_their_own_deadlines():
    _, cells = counts("B")
    for c in cells:
        has = {"request-timeout-s", "timeout-s", "num-ctx"} & set(c.flags)
        assert bool(has) == c.arm.startswith("raw"), c.cell_id
    raw = next(c for c in cells if c.arm.startswith("raw"))
    assert raw.flags == {"encoding": "raw", "precision": 1, "request-timeout-s": 400, "timeout-s": 480, "num-ctx": 16384}


def test_platform_assignment():
    _, cells = counts(platform="colab")
    assert {c.subject for c in cells} == {"qwen3:8b", "llama3.1:8b", "qwen3:14b"}
    _, mac = counts(platform="mac")
    assert not {c.cell_id for c in cells} & {c.cell_id for c in mac}
    assert len(cells) + len(mac) == len(sweep.expand(MATRIX, "A"))


def test_shards_are_disjoint_and_complete():
    whole = {c.cell_id for c in sweep.expand(MATRIX, "A")}
    parts = [{c.cell_id for c in sweep.expand(MATRIX, "A", shard=(i, 3))} for i in range(3)]
    assert sum(len(p) for p in parts) == len(whole)
    assert set().union(*parts) == whole


def test_cell_id_shape():
    c = sweep.expand(MATRIX, "A", studies=["S1"])[0]
    assert c.cell_id.count("/") == 4 and c.cell_id.startswith("S1/sinergym-")
    assert ":" not in c.cell_id


def test_pending_controllers_are_expanded_but_not_runnable():
    _, cells = counts(studies=["S0"])
    assert {c.subject for c in cells if c.subject in sweep.PENDING} == {"tuned_rbc", "ppo", "sac"}
    assert set(sweep.CONTROLLERS) == {"rbc5zone", "rulebased", "greedy"}


def test_estimate_prefers_measured_rates(tmp_path):
    cells = sweep.expand(MATRIX, "A", studies=["S5"])[:1]
    planned = sweep.estimate_hours(cells, MATRIX, tmp_path / "none.csv")
    runs = tmp_path / "runs.csv"
    runs.write_text("cell_id,study,model_or_controller,decisions,wall_s,s_per_decision,platform\n"
                    f"S1/x/full/m/seed0,S1,{cells[0].subject},72,1,1.0,mac\n")
    assert sweep.estimate_hours(cells, MATRIX, runs) < planned


def test_atomic_write_leaves_no_temp_file(tmp_path):
    target = tmp_path / "summary.json"
    sweep.write_json_atomic(target, {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["summary.json"]


def fake_cell(root: Path, study: str, seed: int, sha="aaa", fake=False) -> sweep.Cell:
    cell = sweep.Cell(study, "llm", "sinergym", "mixed", "winter", "full", "m", seed, 1, "mac")
    d = root / cell.cell_id
    d.mkdir(parents=True)
    (d / "summary.json").write_text(json.dumps({"total_kwh": 1.0, "decisions": {"fake_run": fake, "n": {"a": 1}}}))
    (d / "manifest.json").write_text(json.dumps({"cell": sweep.asdict(cell), "cell_id": cell.cell_id, "git_sha": sha}))
    return cell


def test_finish_cell_prunes_and_marks_done(tmp_path):
    cell = sweep.Cell("S1", "llm", "sinergym", "mixed", "winter", "full", "m", 0, 1, "mac")
    d = tmp_path / cell.cell_id
    d.mkdir(parents=True)
    for name in ("telemetry.csv", "decisions.jsonl", "scratch.bin"):
        (d / name).write_text("x")
    (d / "sinergym").mkdir()
    sweep.finish_cell(cell, d, {"total_kwh": 1}, "t0", 1.0, {}, {"git_sha": "a", "dirty": False})
    assert {p.name for p in d.iterdir()} == {"telemetry.csv", "decisions.jsonl", "manifest.json", "summary.json"}


def test_aggregate_flattens_and_rejects_bad_input(tmp_path):
    fake_cell(tmp_path, "S1", 0)
    fake_cell(tmp_path, "S1", 1)
    rows = aggregate.collect(tmp_path, allow_fake=True)
    assert len(rows) == 2 and rows[0]["decisions_n_a"] == 1 and rows[0]["seed"] == 0

    fake_cell(tmp_path, "S1", 2, fake=True)
    with pytest.raises(SystemExit, match="fake"):
        aggregate.collect(tmp_path)


def test_aggregate_fails_on_mixed_shas(tmp_path):
    fake_cell(tmp_path, "S1", 0, sha="aaa")
    fake_cell(tmp_path, "S1", 1, sha="bbb")
    with pytest.raises(SystemExit, match="git SHAs"):
        aggregate.collect(tmp_path)


def test_aggregate_skips_quick_under_a_real_root(tmp_path):
    fake_cell(tmp_path, "S1", 0)
    fake_cell(tmp_path / "quick", "S1", 0)
    assert len(aggregate.collect(tmp_path)) == 1


def test_aggregate_fails_without_manifest(tmp_path):
    cell = fake_cell(tmp_path, "S1", 0)
    (tmp_path / cell.cell_id / "manifest.json").unlink()
    with pytest.raises(SystemExit, match="manifest"):
        aggregate.collect(tmp_path)


@pytest.mark.energyplus
def test_quick_fake_sweep_then_aggregate_and_rerun_is_a_noop(tmp_path):
    eplus = os.environ.get("EPLUS_PATH")
    if not eplus:
        pytest.skip("EPLUS_PATH not set")
    env = {**os.environ, "ENERGYPLUS_DIR": eplus, "PYTHONPATH": f"{REPO_ROOT / 'src'}:{eplus}"}
    sweep_cmd = [sys.executable, str(REPO_ROOT / "scripts/paper/sweep.py"), "--quick", "--fake-llm", "--out", str(tmp_path)]

    def run(*extra):
        return subprocess.run([*sweep_cmd, *extra], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=3600)

    # One S0 cell, then two S1 cells on one climate.
    first = run("--study", "S0", "--shard", "0/108")
    assert first.returncode == 0, first.stderr[-2000:]
    second = run("--study", "S1", "--shard", "0/63")
    assert second.returncode == 0, second.stderr[-2000:]
    done = sorted((tmp_path / "quick").rglob("summary.json"))
    assert len(done) == 3
    again = run("--study", "S1", "--shard", "0/63")
    assert "done 0," in again.stdout and "already done 2" in again.stdout

    agg = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/paper/aggregate.py"), "--root", str(tmp_path), "--quick", "--allow-fake"],
                         env=env, capture_output=True, text=True)
    assert agg.returncode == 0, agg.stderr
    assert "3 runs" in agg.stdout
    refused = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/paper/aggregate.py"), "--root", str(tmp_path), "--quick"],
                             env=env, capture_output=True, text=True)
    assert refused.returncode != 0 and "fake" in refused.stderr
