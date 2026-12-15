"""Grid search for the rule-based controller's four setpoints, per climate and season.

Runs on held-out windows (not the test windows) with a fixed seed, at 60-minute
decisions. Objective: lowest HVAC energy among the combinations whose comfort
kelvin-hours do not exceed RBC5Zone's on the same window. If none qualifies, the
window gets RBC5Zone's own setpoints and says so. Writes config/tuned_rbc.yaml.

Usage: ENERGYPLUS_DIR=$EPLUS_PATH PYTHONPATH=src:$EPLUS_PATH \
       python scripts/paper/tune_rbc.py [--workers 2] [--climate hot] [--season winter] [--max-combos N]

Every run keeps its summary.json under results/paper/tune, so a restart resumes.
"""

import argparse
import itertools
import json
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

SEED = 99
GRID = {
    "occupied_heat_c": (20.0, 21.0, 22.0),
    "occupied_cool_c": (23.5, 24.5, 25.5),
    "unoccupied_heat_c": (15.0, 17.0, 18.3, 20.0),
    "unoccupied_cool_c": (27.0, 28.0, 29.0),
}
OUT_PATH = REPO_ROOT / "config" / "tuned_rbc.yaml"


def combos(limit=None) -> list:
    names = list(GRID)
    out = [dict(zip(names, values)) for values in itertools.product(*GRID.values())]
    return out[:limit] if limit else out


def label_of(params) -> str:
    return "rbc5zone" if params is None else "_".join(f"{v:g}" for v in params.values())


def run_one(job: tuple) -> dict:
    """One run on a held-out window; returns its summary (also saved to disk)."""
    climate, season, params, root = job
    from abms import config, metrics, orchestrator
    from abms.controllers.rbc5zone import RBC5ZoneController
    from abms.controllers.rulebased import RuleBasedController
    from abms.sinergym_plant import runperiod_for_window

    paper = config.load()["paper"]
    cell = Path(root) / f"{climate}_{season}" / label_of(params)
    done = cell / "summary.json"
    if done.exists():
        return json.loads(done.read_text())
    shutil.rmtree(cell, ignore_errors=True)
    cell.mkdir(parents=True)
    controller = RBC5ZoneController() if params is None else RuleBasedController(**params)
    run_dir = orchestrator.run_single(
        "tune", cell, f"tune_{climate}_{season}_{label_of(params)}", plant="sinergym", controller=controller,
        decision_interval_minutes=paper["decision_interval_minutes"], env_id=paper["climates"][climate],
        seed=SEED, runperiod=runperiod_for_window(paper["heldout_windows"][season]),
    )
    summary = metrics.paper_summary(run_dir, paper["comfort_bands"], paper["peak_demand_kw_threshold_by_climate"][climate])
    for child in list(cell.iterdir()):
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    done.write_text(json.dumps({"params": params, **summary}, indent=2, default=str) + "\n")
    return json.loads(done.read_text())


def rbc5zone_setpoints(season: str) -> dict:
    """RBC5Zone's seasonal band as the four rule-based setpoints."""
    from abms import config

    band = config.load()["paper"]["comfort_bands"][season]
    return {"occupied_heat_c": band["min_c"], "occupied_cool_c": band["max_c"],
            "unoccupied_heat_c": band["min_c"], "unoccupied_cool_c": band["max_c"]}


def select(ref: dict, results: list, season: str) -> dict:
    """Entry for one climate and season: the cheapest combination that is no less
    comfortable than the reference. The reference's own setpoints compete too, so
    the result is never worse than the reference on the tuning window."""
    ok = [r for r in results if r["comfort_kelvin_hours"] <= ref["comfort_kelvin_hours"]]
    info = {"ref_kwh": ref["total_hvac_kwh"], "ref_kelvin_hours": ref["comfort_kelvin_hours"],
            "combos": len(results), "combos_meeting_comfort": len(ok)}
    best = min(ok, key=lambda r: r["total_hvac_kwh"], default=None)  # first in grid order on a tie
    if best is None or best["total_hvac_kwh"] >= ref["total_hvac_kwh"]:
        return {"setpoints": rbc5zone_setpoints(season), "source": "rbc5zone", **info}
    return {"setpoints": best["params"], "source": "search", "kwh": best["total_hvac_kwh"],
            "kelvin_hours": best["comfort_kelvin_hours"], **info}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--climate", action="append")
    p.add_argument("--season", action="append")
    p.add_argument("--max-combos", type=int, help="only the first N combinations (timing runs)")
    p.add_argument("--root", default=str(REPO_ROOT / "results" / "paper" / "tune"))
    p.add_argument("--out", default=str(OUT_PATH))
    args = p.parse_args(argv)
    from abms import config

    paper = config.load()["paper"]
    climates = args.climate or list(paper["climates"])
    seasons = args.season or list(paper["heldout_windows"])
    grid = combos(args.max_combos)
    jobs = [(c, s, params, args.root) for c in climates for s in seasons for params in [None, *grid]]
    results, t0 = {}, time.monotonic()
    with ProcessPoolExecutor(args.workers) as pool:
        futures = {pool.submit(run_one, job): job for job in jobs}
        for n, fut in enumerate(as_completed(futures), 1):
            climate, season, params, _ = futures[fut]
            try:
                results[(climate, season, label_of(params))] = fut.result()
            except Exception as e:
                print(f"failed {climate} {season} {label_of(params)}: {e}", flush=True)
            if n % 10 == 0 or n == len(jobs):
                print(f"[{n}/{len(jobs)}] {time.monotonic() - t0:.0f}s", flush=True)
    if len(results) < len(jobs):
        print(f"{len(jobs) - len(results)} runs failed; not writing {args.out}")
        return 1
    entries = {}
    for c in climates:
        for s in seasons:
            ref = results[(c, s, "rbc5zone")]
            mine = [results[(c, s, label_of(params))] for params in grid]
            entries.setdefault(c, {})[s] = select(ref, mine, s)
    doc = {"seed": SEED, "windows": paper["heldout_windows"], "grid": {k: list(v) for k, v in GRID.items()}, "params": entries}
    Path(args.out).write_text(yaml.safe_dump(doc, sort_keys=False))
    print(f"wrote {args.out}")
    for c, by_season in entries.items():
        for s, e in by_season.items():
            print(f"{c} {s}: {e['source']} {e['setpoints']} kwh {e.get('kwh')} vs ref {e['ref_kwh']:.1f}, "
                  f"{e['combos_meeting_comfort']}/{e['combos']} meet comfort")
    return 0


if __name__ == "__main__":
    sys.exit(main())
