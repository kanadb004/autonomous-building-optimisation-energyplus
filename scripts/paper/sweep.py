"""Run the experiment matrix in config/experiments.yaml, one resumable cell at a time.

Usage: ENERGYPLUS_DIR=$EPLUS_PATH PYTHONPATH=src:$EPLUS_PATH \
       python scripts/paper/sweep.py --scope core --platform mac [--study benchmark] [--shard 0/2]
       python scripts/paper/sweep.py --dry-run --scope core
       python scripts/paper/sweep.py --quick --fake-llm --study baselines

A cell is done when its summary.json exists. A failed cell gets error.txt and is
retried on the next invocation. The full scope is the whole matrix, core included.
"""

import argparse
import csv
import datetime
import hashlib
import json
import os
import platform as host
import shutil
import statistics
import subprocess
import sys
import time
import traceback
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from abms import config, guardrails, idf_utils, metrics, orchestrator  # noqa: E402
from abms.controllers.rbc5zone import RBC5ZoneController  # noqa: E402
from abms.controllers.rulebased import GreedySetbackController, RuleBasedController  # noqa: E402

MATRIX_PATH = REPO_ROOT / "config" / "experiments.yaml"
KEEP = {
    "telemetry.csv", "decisions.jsonl", "agent_events.jsonl", "prompts.jsonl.gz", "faults.jsonl",
    "eplusout.err", "run_config.json", "manifest.json", "summary.json",
}
RUNS_COLUMNS = ["cell_id", "study", "model_or_controller", "decisions", "wall_s", "s_per_decision", "platform"]
QUICK_DAYS = 2
TUNED_RBC_PATH = REPO_ROOT / "config" / "tuned_rbc.yaml"
RL_DIR = REPO_ROOT / "results" / "paper" / "rl"
CONTROLLERS = {
    "rbc5zone": RBC5ZoneController,
    "rulebased": RuleBasedController,
    "greedy": lambda: GreedySetbackController(guardrails.SINERGYM_5ZONE_LIMITS),
}


def policy_path(cell) -> Path:
    """The trained policy of a ppo or sac cell: one per algorithm and climate."""
    return RL_DIR / f"{cell.subject}_{cell.climate}" / "model.zip"


def build_controller(cell):
    """tuned_rbc reads its setpoints for the cell's climate and season from
    config/tuned_rbc.yaml; ppo and sac load their saved policy."""
    if cell.subject == "tuned_rbc":
        tuned = yaml.safe_load(TUNED_RBC_PATH.read_text())["params"][cell.climate][cell.season]
        return RuleBasedController(**tuned["setpoints"])
    if cell.subject in ("ppo", "sac"):
        from abms.rl import PolicyController

        path = policy_path(cell)
        if not path.exists():
            raise FileNotFoundError(f"no trained policy at {path}")
        return PolicyController(path)
    return CONTROLLERS[cell.subject]()


@dataclass(frozen=True)
class Cell:
    study: str
    kind: str  # controller or llm
    plant: str
    climate: str
    season: str
    arm: str
    subject: str  # controller or model tag
    seed: int
    days: int
    platform: str
    flags: dict = field(default_factory=dict, hash=False, compare=False)
    deadline: bool = False

    @property
    def cell_id(self) -> str:
        return f"{self.study}/{self.plant}-{self.climate}-{self.season}/{self.arm}/{self.subject.replace(':', '_')}/seed{self.seed}"


def load_matrix(path=MATRIX_PATH) -> dict:
    return yaml.safe_load(Path(path).read_text())


def deadline_s(matrix: dict, subject: str):
    """The model's faults deadline in seconds, or None when it has none."""
    return matrix["s4_deadline_s"].get(subject)


def expand(matrix: dict, scope: str = "core", studies=None, platform=None, shard=None, prefixes=None) -> list:
    """Cells of the chosen scope (full includes core), sorted by id, filtered, then
    one shard i/n of what is left."""
    on_colab = {m for m in matrix["platforms"]["colab"]}
    cells = {}
    for name, st in matrix["studies"].items():
        if studies and name not in studies:
            continue
        def pick(d):
            return (d.get("full") or d.get("core")) if scope == "full" else d.get("core")

        seeds = pick(st["seeds"])
        if not seeds:
            continue
        if st["kind"] == "controller":
            subjects, variants = st["controllers"], [{"arm": "controller", "flags": {}}]
        else:
            subjects, variants = pick(st["models"]), st["variants"]
        for climate in st["climates"]:
            for season in st["seasons"]:
                for variant in variants:
                    flags = dict(variant["flags"])
                    if variant.get("raw"):
                        flags.update(matrix["raw_flags"])
                    for subject in subjects:
                        subject_flags = dict(flags)
                        if variant.get("near"):
                            subject_flags["fault-latency-s"] = matrix["s4_near_latency_s"][subject]
                        where = "colab" if subject in on_colab else "mac"
                        for seed in seeds:
                            cell = Cell(name, st["kind"], st["plant"], climate, season, variant["arm"], subject, seed,
                                        matrix["windows_days"][st["window"]], where, subject_flags, bool(variant.get("deadline")))
                            cells[cell.cell_id] = cell
    chosen = [c for _, c in sorted(cells.items()) if not platform or c.platform == platform]
    if prefixes:
        chosen = [c for c in chosen if c.cell_id.startswith(tuple(prefixes))]
    if shard:
        i, n = shard
        chosen = chosen[i::n]
    return chosen


def injected_wait_s(cell: Cell, matrix: dict) -> float:
    """Seconds the fault injection adds: a latency wait per decision, a full
    deadline per dropped decision."""
    deadline = deadline_s(matrix, cell.subject) or matrix["planning"]["unset_deadline_s"]
    n = cell.days * 24
    latency = min(float(cell.flags.get("fault-latency-s", 0)), deadline)
    return n * latency + n * float(cell.flags.get("fault-timeout-p", 0)) * deadline


def measured_rates(runs_csv: Path) -> dict:
    """Median s per decision in runs.csv, by (model, raw). The structured rate
    comes from fault-free benchmark cells only, the raw rate from raw cells."""
    seen = {}
    if runs_csv.exists():
        for r in csv.DictReader(runs_csv.open()):
            arm = r["cell_id"].split("/")[2]
            raw = arm.startswith("raw")
            if raw or (r["study"] == "benchmark" and arm == "full"):
                seen.setdefault((r["model_or_controller"], raw), []).append(float(r["s_per_decision"]))
    return {key: statistics.median(values) for key, values in seen.items()}


def estimate_hours(cells: list, matrix: dict, runs_csv: Path) -> float:
    """sum(decisions x s per decision) + injected waits + per-run overhead.
    Measured rates in runs.csv override the planning ones; a native decision
    costs native_calls structured ones."""
    plan = matrix["planning"]
    seen = measured_rates(runs_csv)
    total = 0.0
    for c in cells:
        if c.kind == "controller":
            total += plan["non_llm_run_s"]
            continue
        raw = c.arm.startswith("raw")
        rate = seen.get((c.subject, raw))
        if rate is None:
            if raw:
                rate = plan["raw_s_per_decision"]
            elif c.platform == "mac":
                rate = plan["mac_s_per_decision"].get(c.subject, plan["colab_s_per_decision"])
            else:
                rate = plan["colab_s_per_decision"]
        if c.flags.get("mode") == "native":
            rate *= plan["native_calls"]
        total += c.days * 24 * rate + injected_wait_s(c, matrix) + plan["sim_overhead_s"]
    return total / 3600


def write_json_atomic(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str) + "\n")
    os.replace(tmp, path)


def git_state() -> dict:
    run = lambda *a: subprocess.run(["git", *a], cwd=REPO_ROOT, capture_output=True, text=True).stdout.strip()  # noqa: E731
    return {"git_sha": run("rev-parse", "HEAD"), "dirty": bool(run("status", "--porcelain"))}


def tool_versions(models: set) -> dict:
    """Best effort: a missing tool is recorded as null, never an error."""
    from importlib import metadata

    out = {"python": sys.version.split()[0], "energyplus": Path(os.environ.get("ENERGYPLUS_DIR", "")).name or None}
    try:
        out["sinergym"] = metadata.version("sinergym")
    except Exception:
        out["sinergym"] = None
    host_url = config.llm_agent_config()["host"]
    try:
        out["ollama"] = json.load(urllib.request.urlopen(f"{host_url}/api/version", timeout=5))["version"]
        import ollama

        digests = {m.model: m.digest for m in ollama.Client(host=host_url).list().models}
        out["model_digests"] = {m: digests.get(m) or digests.get(f"{m}:latest") for m in models}
    except Exception:
        out["ollama"], out["model_digests"] = None, {}
    return out


def power_state() -> dict:
    """Power source and Low Power Mode from pmset; null where unavailable."""
    out = {"power_source": None, "low_power_mode": None}
    try:
        batt = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
        if "'AC Power'" in batt:
            out["power_source"] = "ac"
        elif "'Battery Power'" in batt:
            out["power_source"] = "battery"
        for line in subprocess.run(["pmset", "-g"], capture_output=True, text=True, timeout=5).stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "lowpowermode":
                out["low_power_mode"] = parts[1] == "1"
    except Exception:
        pass
    return out


def throughput(summary: dict) -> dict:
    """Median prefill and generation tokens/s of a cell; null when not measured."""
    d = summary.get("decisions") or {}
    out = {}
    for key, name in (("prefill_tokens_per_s_p50", "prefill_tokens_per_s"), ("generation_tokens_per_s_p50", "generation_tokens_per_s")):
        v = d.get(key)
        out[name] = v if isinstance(v, (int, float)) and v == v else None
    return out


def host_class() -> str:
    return "mac" if host.system() == "Darwin" else "colab" if Path("/content").exists() else "linux"


def window_dates(season: str, days: int, paper: dict) -> list:
    m0, d0, *_ = paper["windows"][season]
    end = datetime.date(1991, m0, d0) + datetime.timedelta(days=days - 1)
    return [m0, d0, end.month, end.day]


def run_cell(cell: Cell, cell_dir: Path, matrix: dict, fake: bool) -> dict:
    paper = config.load()["paper"]
    cfg = config.load()
    window = window_dates(cell.season, cell.days, paper) if cell.plant == "sinergym" else None
    if cell.kind == "controller":
        from abms.sinergym_plant import runperiod_for_window

        controller = build_controller(cell)
        run_dir = orchestrator.run_single(
            cell.subject, cell_dir, cell.cell_id.replace("/", "_"), plant="sinergym", controller=controller,
            decision_interval_minutes=paper["decision_interval_minutes"], env_id=paper["climates"][cell.climate],
            seed=cell.seed, runperiod=runperiod_for_window(window),
        )
        for child in run_dir.iterdir():
            shutil.move(child, cell_dir / child.name)
        run_dir.rmdir()
    else:
        from abms import agent_runner

        argv = ["--plant", cell.plant, "--climate", cell.climate, "--season", cell.season, "--seed", str(cell.seed),
                "--period-days", str(cell.days), "--output-dir", str(cell_dir), "--run-id", cell.cell_id.replace("/", "_"),
                "--decision-interval-minutes", str(paper["decision_interval_minutes"])]
        if cell.plant == "native":
            m0, d0, m1, d1 = window_dates(cell.season, cell.days, paper)
            idf = idf_utils.with_run_period(orchestrator.DEFAULT_IDF, m0, d0, m1, d1, cell_dir / "building.idf")
            argv += ["--idf", str(idf), "--epw", str(orchestrator.DEFAULT_EPW)]
        flags = dict(cell.flags)
        if cell.deadline and not fake:
            flags["timeout-s"] = deadline_s(matrix, cell.subject)
        for key, value in flags.items():
            argv += [f"--{key}"] if value is True else [f"--{key}", str(value)]
        argv += ["--fake-llm"] if fake else ["--model", cell.subject]
        agent_runner.run(argv)
    errs = sorted(p for p in cell_dir.rglob("eplusout.err") if p.parent != cell_dir)
    if errs:
        shutil.copy(errs[-1], cell_dir / "eplusout.err")
    bands = paper["comfort_bands"]
    threshold = paper["peak_demand_kw_threshold_by_climate"].get(cell.climate, cfg["peak_demand_kw_threshold"])
    summary = metrics.paper_summary(cell_dir, bands, threshold)
    expected = cell.days * 24
    if (summary.get("n_decisions") or 0) < 0.9 * expected:
        raise RuntimeError(f"run ended early: {summary.get('n_decisions')} of about {expected} decisions")
    return summary


def finish_cell(cell: Cell, cell_dir: Path, summary: dict, started: str, wall_s: float, versions: dict, git: dict) -> None:
    """Manifest, prune, then summary.json last: its presence means the cell is done."""
    write_json_atomic(cell_dir / "manifest.json", {
        "cell": asdict(cell), "cell_id": cell.cell_id, "seed": cell.seed, **git, **versions,
        **throughput(summary), "platform": cell.platform, "host_class": host_class(), "hostname": host.node(), "started": started,
        "ended": datetime.datetime.now().isoformat(timespec="seconds"), "wall_s": wall_s,
    })
    for path in cell_dir.iterdir():
        if path.name not in KEEP:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    write_json_atomic(cell_dir / "summary.json", summary)


def append_run(runs_csv: Path, cell: Cell, summary: dict, wall_s: float) -> None:
    n = summary.get("n_decisions") or 0
    fresh = not runs_csv.exists()
    with runs_csv.open("a", newline="") as f:
        w = csv.writer(f)
        if fresh:
            w.writerow(RUNS_COLUMNS)
        spd = (wall_s - (summary.get("warmup_s") or 0)) / n if n else ""
        w.writerow([cell.cell_id, cell.study, cell.subject, n, round(wall_s, 1), round(spd, 2) if spd != "" else "", cell.platform])


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--study", action="append", help="repeatable; default all")
    p.add_argument("--scope", choices=["core", "full"], default="core", help="full is the whole matrix, core included")
    p.add_argument("--platform", choices=["mac", "colab"])
    p.add_argument("--cell", action="append", help="repeatable; only cells whose id starts with this")
    p.add_argument("--shard", help="i/n: this process runs every n-th cell from i")
    p.add_argument("--quick", action="store_true", help=f"{QUICK_DAYS}-day windows, written under <out>/quick")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--out", default=str(REPO_ROOT / "results" / "paper"))
    p.add_argument("--fake-llm", action="store_true", help="rule-based stand-in for the model; needs --quick")
    p.add_argument("--matrix", default=str(MATRIX_PATH))
    args = p.parse_args(argv)
    if args.fake_llm and not args.quick:
        p.error("--fake-llm writes fake results and needs --quick")
    shard = tuple(int(x) for x in args.shard.split("/")) if args.shard else None
    matrix = load_matrix(args.matrix)
    cells = expand(matrix, args.scope, args.study, args.platform, shard, args.cell)
    if args.quick:
        cells = [Cell(**{**asdict(c), "days": QUICK_DAYS}) for c in cells]
    out = Path(args.out)
    root = out / "quick" if args.quick else out
    runs_csv = root / "runs.csv"

    if args.dry_run:
        for study in dict.fromkeys(c.study for c in cells):
            mine = [c for c in cells if c.study == study]
            print(f"{study}: {len(mine)} runs, {sum(c.days * 24 for c in mine if c.kind == 'llm')} LLM decisions, "
                  f"{estimate_hours(mine, matrix, runs_csv):.1f} h")
        for where in ("mac", "colab"):
            mine = [c for c in cells if c.platform == where]
            print(f"{where}: {len(mine)} runs, {estimate_hours(mine, matrix, runs_csv):.1f} h")
        print(f"total: {len(cells)} runs, {estimate_hours(cells, matrix, runs_csv):.1f} h")
        return 0
    git = git_state()
    if git["dirty"] and not args.quick:
        p.error("the working tree is dirty; commit first (--quick may run dirty)")
    unset = sorted({c.subject for c in cells if c.deadline and deadline_s(matrix, c.subject) is None})
    if not args.fake_llm and unset:
        p.error(f"s4_deadline_s has no value for {', '.join(unset)}; measure it from pilot runs before any faults cell runs")
    todo = [c for c in cells if not (root / c.cell_id / "summary.json").exists()]
    versions = tool_versions({c.subject for c in todo if c.kind == "llm"}) if todo and not args.fake_llm else {}
    done = failed = 0
    for n, cell in enumerate(todo, 1):
        cell_dir = root / cell.cell_id
        shutil.rmtree(cell_dir, ignore_errors=True)
        cell_dir.mkdir(parents=True)
        print(f"[{n}/{len(todo)}] {cell.cell_id}", flush=True)
        started, t0 = datetime.datetime.now().isoformat(timespec="seconds"), time.monotonic()
        power = power_state()
        try:
            summary = run_cell(cell, cell_dir, matrix, args.fake_llm)
            wall = time.monotonic() - t0
            extra = {"policy_sha256": hashlib.sha256(policy_path(cell).read_bytes()).hexdigest()} if cell.subject in ("ppo", "sac") else {}
            finish_cell(cell, cell_dir, summary, started, wall, {**versions, **power, **extra}, git)
            append_run(runs_csv, cell, summary, wall)
            done += 1
        except (Exception, SystemExit):
            (cell_dir / "error.txt").write_text(traceback.format_exc())
            failed += 1
            print(f"  failed, see {cell_dir / 'error.txt'}", flush=True)
    print(f"done {done}, already done {len(cells) - len(todo)}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
