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


def counts(scope="core", **kw):
    cells = sweep.expand(MATRIX, scope, **kw)
    return Counter(c.study for c in cells), cells


def test_core_runs_per_study():
    by_study, cells = counts()
    # The encoding study is 8 conditions: raw runs at precision 1 only.
    assert by_study == {"baselines": 108, "benchmark": 126, "guardrail_ablation": 36, "encoding": 96, "faults": 252, "native_tools": 28}
    assert len(cells) == len({c.cell_id for c in cells})


def test_core_llm_decision_counts():
    _, cells = counts()
    decisions = Counter()
    for c in cells:
        if c.kind == "llm":
            decisions[c.study] += c.days * 24
    assert decisions == {"benchmark": 21168, "guardrail_ablation": 6048, "encoding": 6912, "faults": 18144, "native_tools": 2016}


def test_full_scope_adds_to_core():
    by_study, cells = counts("full")
    ids_core = {c.cell_id for c in sweep.expand(MATRIX, "core")}
    assert ids_core < {c.cell_id for c in cells}
    assert by_study["plant_replication"] == 12 and by_study["baselines"] == 180 and by_study["guardrail_ablation"] == 210 and by_study["encoding"] == 144


def test_faults_pairs_every_condition_with_no_fallback():
    _, cells = counts(studies=["faults"])
    assert {c.arm for c in cells}.__len__() == 21
    assert {c.subject for c in cells} == {"qwen3:4b-q4_K_M", "phi4-mini"}
    assert sum(c.flags.get("no-fallback", False) is True for c in cells) == 11 * 6 * 2


def test_near_deadline_latency_and_deadline_come_from_the_cells_own_model():
    _, cells = counts(studies=["faults"])
    for model, latency, deadline in (("qwen3:4b-q4_K_M", 14, 25), ("phi4-mini", MATRIX["s4_near_latency_s"]["phi4-mini"], 17)):
        near = [c for c in cells if c.subject == model and "near" in c.arm]
        assert len(near) == 2 * 2 * 3 and {c.flags["fault-latency-s"] for c in near} == {latency}
        assert sweep.deadline_s(MATRIX, model) == deadline
    # The near-deadline level sits below its own model's deadline.
    assert all(MATRIX["s4_near_latency_s"][m] < sweep.deadline_s(MATRIX, m) for m in MATRIX["s4_near_latency_s"])
    assert all(c.deadline for c in cells)


def test_faults_wait_is_priced_with_the_models_deadline():
    cells = {(c.subject, c.arm): c for c in sweep.expand(MATRIX, "core", ["faults"])}
    long_wait = cells[("phi4-mini", "latency30")]
    assert sweep.injected_wait_s(long_wait, MATRIX) == 72 * 17
    assert sweep.injected_wait_s(cells[("qwen3:4b-q4_K_M", "latency30")], MATRIX) == 72 * 25


def test_raw_cells_alone_carry_their_own_deadlines():
    _, cells = counts("full")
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
    assert len(cells) + len(mac) == len(sweep.expand(MATRIX, "core"))


def test_shards_are_disjoint_and_complete():
    whole = {c.cell_id for c in sweep.expand(MATRIX, "core")}
    parts = [{c.cell_id for c in sweep.expand(MATRIX, "core", shard=(i, 3))} for i in range(3)]
    assert sum(len(p) for p in parts) == len(whole)
    assert set().union(*parts) == whole


def test_cell_id_shape():
    c = sweep.expand(MATRIX, "core", studies=["benchmark"])[0]
    assert c.cell_id.count("/") == 4 and c.cell_id.startswith("benchmark/sinergym-")
    assert ":" not in c.cell_id


def test_every_baseline_arm_can_be_built(tmp_path, monkeypatch):
    _, cells = counts(studies=["baselines"])
    assert not hasattr(sweep, "PENDING")
    assert {c.subject for c in cells} == {"rbc5zone", "rulebased", "tuned_rbc", "greedy", "ppo", "sac"}
    tuned = next(c for c in cells if c.subject == "tuned_rbc" and c.climate == "mixed" and c.season == "summer")
    ctrl = sweep.build_controller(tuned)
    assert ctrl.decide({"occupied": True}) == (ctrl.occupied_heat_c, ctrl.occupied_cool_c)
    expected = sweep.yaml.safe_load(sweep.TUNED_RBC_PATH.read_text())["params"]["mixed"]["summer"]["setpoints"]
    assert ctrl.unoccupied_cool_c == expected["unoccupied_cool_c"]
    pytest.importorskip("gymnasium")
    rl_cell = next(c for c in cells if c.subject == "sac" and c.climate == "cool")
    assert sweep.policy_path(rl_cell).parts[-3:] == ("rl", "sac_cool", "model.zip")
    monkeypatch.setattr(sweep, "RL_DIR", tmp_path)
    with pytest.raises(FileNotFoundError, match="no trained policy"):
        sweep.build_controller(rl_cell)


def test_tuned_file_covers_every_climate_and_season_inside_the_limits():
    from abms import guardrails

    tuned = sweep.yaml.safe_load(sweep.TUNED_RBC_PATH.read_text())["params"]
    lim = guardrails.SINERGYM_5ZONE_LIMITS
    assert set(tuned) == {"hot", "mixed", "cool"}
    for by_season in tuned.values():
        assert set(by_season) == {"winter", "summer"}
        for e in by_season.values():
            sp = e["setpoints"]
            assert e["source"] in ("search", "rbc5zone") and set(sp) == {"occupied_heat_c", "occupied_cool_c", "unoccupied_heat_c", "unoccupied_cool_c"}
            assert lim.heating_min_c <= sp["occupied_heat_c"] <= sp["unoccupied_cool_c"] <= lim.cooling_max_c


def test_estimate_prefers_measured_rates(tmp_path):
    cells = sweep.expand(MATRIX, "core", studies=["native_tools"])[:1]
    planned = sweep.estimate_hours(cells, MATRIX, tmp_path / "none.csv")
    runs = tmp_path / "runs.csv"
    runs.write_text("cell_id,study,model_or_controller,decisions,wall_s,s_per_decision,platform\n"
                    f"benchmark/x/full/m/seed0,benchmark,{cells[0].subject},72,1,1.0,mac\n")
    assert sweep.estimate_hours(cells, MATRIX, runs) < planned


def test_estimate_takes_rates_only_from_clean_rows(tmp_path):
    cells = sweep.expand(MATRIX, "core")
    one = lambda study, arm: next(c for c in cells if c.study == study and c.subject == "qwen3:4b-q4_K_M" and c.arm == arm)  # noqa: E731
    rows = [("benchmark", "full", 30), ("faults", "latency30", 90), ("native_tools", "native", 200),
            ("guardrail_ablation", "no_guardrail", 70), ("encoding", "toon-p1", 10), ("encoding", "raw-p1", 150)]
    runs = tmp_path / "runs.csv"
    runs.write_text("cell_id,study,model_or_controller,decisions,wall_s,s_per_decision,platform\n" + "".join(
        f"{study}/x/{arm}/qwen3_4b-q4_K_M/seed0,{study},qwen3:4b-q4_K_M,48,1,{rate},mac\n" for study, arm, rate in rows))
    assert sweep.measured_rates(runs) == {("qwen3:4b-q4_K_M", False): 30, ("qwen3:4b-q4_K_M", True): 150}
    hrs = lambda c: sweep.estimate_hours([c], MATRIX, runs)  # noqa: E731
    over = MATRIX["planning"]["sim_overhead_s"]
    assert abs(hrs(one("benchmark", "full")) - (168 * 30 + over) / 3600) < 1e-9
    assert abs(hrs(one("native_tools", "native")) - (72 * 30 * MATRIX["planning"]["native_calls"] + over) / 3600) < 1e-9
    assert abs(hrs(one("encoding", "raw-p1")) - (72 * 150 + over) / 3600) < 1e-9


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
    cell = sweep.Cell("benchmark", "llm", "sinergym", "mixed", "winter", "full", "m", 0, 1, "mac")
    d = tmp_path / cell.cell_id
    d.mkdir(parents=True)
    for name in ("telemetry.csv", "decisions.jsonl", "scratch.bin"):
        (d / name).write_text("x")
    (d / "sinergym").mkdir()
    sweep.finish_cell(cell, d, {"total_kwh": 1}, "t0", 1.0, {}, {"git_sha": "a", "dirty": False})
    assert {p.name for p in d.iterdir()} == {"telemetry.csv", "decisions.jsonl", "manifest.json", "summary.json"}


def test_aggregate_flattens_and_rejects_bad_input(tmp_path):
    fake_cell(tmp_path, "benchmark", 0)
    fake_cell(tmp_path, "benchmark", 1)
    rows = aggregate.collect(tmp_path, allow_fake=True)
    assert len(rows) == 2 and rows[0]["decisions_n_a"] == 1 and rows[0]["seed"] == 0

    fake_cell(tmp_path, "benchmark", 2, fake=True)
    with pytest.raises(SystemExit, match="fake"):
        aggregate.collect(tmp_path)


def test_aggregate_fails_on_mixed_shas(tmp_path):
    fake_cell(tmp_path, "benchmark", 0, sha="aaa")
    fake_cell(tmp_path, "benchmark", 1, sha="bbb")
    with pytest.raises(SystemExit, match="git SHAs"):
        aggregate.collect(tmp_path)


def test_accepted_extra_sha_is_allowed_and_unlisted_is_not(tmp_path):
    fake_cell(tmp_path, "benchmark", 0, sha="aaa")
    fake_cell(tmp_path, "benchmark", 1, sha="aaa")
    fake_cell(tmp_path, "benchmark", 2, sha="bbb")
    assert len(aggregate.collect(tmp_path, accepted={"bbb"})) == 3
    with pytest.raises(SystemExit, match="accepted_shas"):
        aggregate.collect(tmp_path, accepted=set())
    with pytest.raises(SystemExit, match="accepted_shas"):
        aggregate.collect(tmp_path, accepted={"ccc"})


def test_accepted_shas_default_is_read_from_the_matrix():
    assert aggregate.accepted_shas() == {"8372eafb1b1731b2358d0476de92a53af93501dc"}


def test_reference_rows_are_derived_for_every_model_of_the_two_studies(tmp_path, monkeypatch):
    seen = []

    def stub(run_dir, bands, threshold, **kw):
        seen.append((kw["window_days"], run_dir))
        return {"total_kwh": 3.0}

    monkeypatch.setattr(aggregate.metrics, "paper_summary", stub)
    made = {}
    for model in ("qwen3:4b-q4_K_M", "phi4-mini", "qwen2.5:3b-instruct"):
        cell = sweep.Cell("benchmark", "llm", "sinergym", "mixed", "winter", "full", model, 0, 7, "mac")
        d = tmp_path / cell.cell_id
        d.mkdir(parents=True)
        (d / "summary.json").write_text(json.dumps({"total_kwh": 9.0}))
        (d / "manifest.json").write_text(json.dumps({"cell": sweep.asdict(cell), "cell_id": cell.cell_id, "git_sha": "aaa"}))
        made[model] = cell
    rows = aggregate.collect(tmp_path)
    derived = [r for r in rows if r["derived"]]
    # The two study models get a reference in both studies; the third model in neither.
    assert sorted((r["study"], r["subject"]) for r in derived) == sorted(
        (study, model) for study in ("encoding", "faults") for model in ("qwen3:4b-q4_K_M", "phi4-mini"))
    assert all(window == 3 for window, _ in seen) and len(seen) == 2
    for r in derived:
        assert r["derived_from"] == made[r["subject"]].cell_id and r["days"] == 3 and r["total_kwh"] == 3.0
    assert len({r["cell_id"] for r in rows}) == len(rows) == 7
    assert [r["total_kwh"] for r in rows if not r["derived"]] == [9.0] * 3


def test_dry_run_prices_models_raw_and_injected_waits():
    plan = MATRIX["planning"]
    cells = {c.cell_id: c for c in sweep.expand(MATRIX, "core")}
    one = lambda study, subject, arm=None: next(  # noqa: E731
        c for c in cells.values() if c.study == study and c.subject == subject and (arm is None or c.arm == arm))
    none = Path("/nonexistent.csv")
    hrs = lambda c: sweep.estimate_hours([c], MATRIX, none)  # noqa: E731
    slow, fast = one("benchmark", "qwen3:4b-q4_K_M"), one("benchmark", "phi4-mini")
    assert hrs(slow) > hrs(fast)
    rate = plan["mac_s_per_decision"]["qwen3:4b-q4_K_M"]
    assert abs(hrs(slow) - (168 * rate + plan["sim_overhead_s"]) / 3600) < 1e-9
    assert hrs(one("encoding", "qwen3:4b-q4_K_M", "raw-p1")) > 3 * hrs(one("encoding", "qwen3:4b-q4_K_M", "toon-p1"))
    base = 72 * rate + plan["sim_overhead_s"]
    assert abs(hrs(one("faults", "qwen3:4b-q4_K_M", "latency30")) - (base + 72 * min(30, MATRIX["s4_deadline_s"]["qwen3:4b-q4_K_M"])) / 3600) < 1e-9
    assert abs(hrs(one("faults", "qwen3:4b-q4_K_M", "timeout10")) - (base + 72 * 0.10 * MATRIX["s4_deadline_s"]["qwen3:4b-q4_K_M"]) / 3600) < 1e-9


def test_reference_models_are_in_the_benchmark_and_the_planning_rates():
    for name in aggregate.REFERENCE_STUDIES:
        models = MATRIX["studies"][name]["models"]["core"]
        assert models == ["qwen3:4b-q4_K_M", "phi4-mini"]
        assert set(models) <= set(MATRIX["studies"]["benchmark"]["models"]["core"])
        assert set(models) <= set(MATRIX["planning"]["mac_s_per_decision"])
    assert set(MATRIX["s4_deadline_s"]) == set(MATRIX["s4_near_latency_s"]) == set(MATRIX["studies"]["faults"]["models"]["core"])


def test_aggregate_skips_quick_under_a_real_root(tmp_path):
    fake_cell(tmp_path, "benchmark", 0)
    fake_cell(tmp_path / "quick", "benchmark", 0)
    assert len(aggregate.collect(tmp_path)) == 1


def test_aggregate_ignores_search_and_policy_folders(tmp_path):
    fake_cell(tmp_path, "benchmark", 0)
    for name in ("tune", "rl", "rl_smoke", "pilot", "baselines_wrong_reward"):
        (tmp_path / name / "x").mkdir(parents=True)
        (tmp_path / name / "x" / "summary.json").write_text("{}")
    assert len(aggregate.collect(tmp_path)) == 1


def test_aggregate_fails_without_manifest(tmp_path):
    cell = fake_cell(tmp_path, "benchmark", 0)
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

    # One baseline cell, then two benchmark cells.
    first = run("--study", "baselines", "--shard", "0/108")
    assert first.returncode == 0, first.stderr[-2000:]
    second = run("--study", "benchmark", "--shard", "0/63")
    assert second.returncode == 0, second.stderr[-2000:]
    done = sorted((tmp_path / "quick").rglob("summary.json"))
    assert len(done) == 3
    again = run("--study", "benchmark", "--shard", "0/63")
    assert "done 0," in again.stdout and "already done 2" in again.stdout

    agg = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/paper/aggregate.py"), "--root", str(tmp_path), "--quick", "--allow-fake"],
                         env=env, capture_output=True, text=True)
    assert agg.returncode == 0, agg.stderr
    assert "3 runs" in agg.stdout
    refused = subprocess.run([sys.executable, str(REPO_ROOT / "scripts/paper/aggregate.py"), "--root", str(tmp_path), "--quick"],
                             env=env, capture_output=True, text=True)
    assert refused.returncode != 0 and "fake" in refused.stderr


def test_throughput_and_power_state_are_null_not_errors(monkeypatch):
    assert sweep.throughput({}) == {"prefill_tokens_per_s": None, "generation_tokens_per_s": None}
    nan = float("nan")
    assert sweep.throughput({"decisions": {"prefill_tokens_per_s_p50": nan}})["prefill_tokens_per_s"] is None
    assert sweep.throughput({"decisions": {"prefill_tokens_per_s_p50": 160.5, "generation_tokens_per_s_p50": 30.0}}) == {
        "prefill_tokens_per_s": 160.5, "generation_tokens_per_s": 30.0}

    def boom(*a, **k):
        raise FileNotFoundError("pmset")

    monkeypatch.setattr(sweep.subprocess, "run", boom)
    assert sweep.power_state() == {"power_source": None, "low_power_mode": None}


def test_power_state_parses_pmset(monkeypatch):
    out = {"batt": "Now drawing from 'AC Power'\n -InternalBattery-0 100%", "all": "System-wide power settings:\n lowpowermode         1\n sleep 1"}

    def fake(cmd, **k):
        class R:
            stdout = out["batt"] if "batt" in cmd else out["all"]
        return R

    monkeypatch.setattr(sweep.subprocess, "run", fake)
    assert sweep.power_state() == {"power_source": "ac", "low_power_mode": True}


def test_manifest_carries_throughput_and_power(tmp_path):
    cell = sweep.expand(sweep.load_matrix(), "core", ["baselines"])[0]
    summary = {"decisions": {"prefill_tokens_per_s_p50": 160.0, "generation_tokens_per_s_p50": 25.0}}
    sweep.finish_cell(cell, tmp_path, summary, "t0", 1.0, {"power_source": "ac", "low_power_mode": False}, {"git_sha": "x", "dirty": False})
    m = json.loads((tmp_path / "manifest.json").read_text())
    assert (m["prefill_tokens_per_s"], m["generation_tokens_per_s"], m["power_source"], m["low_power_mode"]) == (160.0, 25.0, "ac", False)


def test_aggregate_row_carries_throughput_and_power(tmp_path):
    cell = fake_cell(tmp_path, "benchmark", 0)
    mpath = tmp_path / cell.cell_id / "manifest.json"
    m = json.loads(mpath.read_text())
    m.update(prefill_tokens_per_s=161.0, generation_tokens_per_s=22.0, power_source="ac", low_power_mode=False)
    mpath.write_text(json.dumps(m))
    (row,) = aggregate.collect(tmp_path, allow_fake=True)
    assert (row["prefill_tokens_per_s"], row["power_source"], row["low_power_mode"]) == (161.0, "ac", False)
    fake_cell(tmp_path, "benchmark", 1)
    assert aggregate.collect(tmp_path, allow_fake=True)[1]["power_source"] is None


def test_aggregate_row_carries_own_change_pct(tmp_path):
    cell = fake_cell(tmp_path, "benchmark", 0)
    path = tmp_path / cell.cell_id / "summary.json"
    path.write_text(json.dumps({"decisions": {"fake_run": False, "own_change_pct": 27.5}}))
    (row,) = aggregate.collect(tmp_path)
    assert row["decisions_own_change_pct"] == 27.5
