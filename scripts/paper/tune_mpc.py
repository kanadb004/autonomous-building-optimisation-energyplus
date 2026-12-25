"""Pick the MPC comfort weight w per climate and season, and check the model
against the occupancy rule-based controller.

Runs on the tuning (held-out) windows with a fixed seed. Objective, as for the
tuned rule-based controller: lowest HVAC energy among the weights whose comfort
kelvin-hours do not exceed RBC5Zone's on the same window; if none does, the
weight with the fewest kelvin-hours. Writes each w into config/mpc_rom.yaml.

The controller is kept only if every climate and season has a validation
temperature RMSE of at most 0.5 C and the tuned MPC uses less energy than the
untuned rule-based controller with no more kelvin-hours.

Usage: ENERGYPLUS_DIR=$EPLUS_PATH PYTHONPATH=src:$EPLUS_PATH \
       python scripts/paper/tune_mpc.py [--workers 8] [--root DIR]

Every run keeps its summary.json under the root, so a restart resumes.
"""

import argparse
import json
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from abms import config  # noqa: E402
from abms.controllers import mpc  # noqa: E402

SEED = 99
WEIGHTS = (0.01, 0.0373, 0.139, 0.518, 1.93, 7.2, 26.8, 100.0)  # kWh per K.h, log-spaced
REFERENCES = ("rbc5zone", "rulebased", "tuned_rbc")
MAX_RMSE_C = 0.5


def run_one(job: tuple) -> dict:
    """One run on a tuning window; returns its summary (also saved to disk)."""
    climate, season, subject, root, rom = job
    from abms import metrics, orchestrator
    from abms.controllers.rbc5zone import RBC5ZoneController
    from abms.controllers.rulebased import RuleBasedController
    from abms.sinergym_plant import runperiod_for_window

    paper = config.load()["paper"]
    cell = Path(root) / f"{climate}_{season}" / str(subject)
    done = cell / "summary.json"
    if done.exists():
        return json.loads(done.read_text())
    shutil.rmtree(cell, ignore_errors=True)
    cell.mkdir(parents=True)
    env_id = paper["climates"][climate]
    if subject == "rbc5zone":
        controller = RBC5ZoneController()
    elif subject == "rulebased":
        controller = RuleBasedController()
    elif subject == "tuned_rbc":
        tuned = yaml.safe_load((REPO_ROOT / "config" / "tuned_rbc.yaml").read_text())
        controller = RuleBasedController(**tuned["params"][climate][season]["setpoints"])
    else:  # an MPC weight
        controller = mpc.load(climate, season, env_id, paper["comfort_bands"], w=subject, path=rom)
    run_dir = orchestrator.run_single(
        "tune", cell, f"tune_{climate}_{season}_{subject}", plant="sinergym", controller=controller,
        decision_interval_minutes=paper["decision_interval_minutes"], env_id=env_id,
        seed=SEED, runperiod=runperiod_for_window(paper["heldout_windows"][season]),
    )
    summary = metrics.paper_summary(run_dir, paper["comfort_bands"], paper["peak_demand_kw_threshold_by_climate"][climate])
    for child in list(cell.iterdir()):
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    done.write_text(json.dumps({"subject": subject, **summary}, indent=2, default=str) + "\n")
    return json.loads(done.read_text())


def select(ref: dict, results: dict) -> tuple:
    """(w, met_comfort) from {w: summary}."""
    ok = {w: r for w, r in results.items() if r["comfort_kelvin_hours"] <= ref["comfort_kelvin_hours"]}
    if ok:
        return min(ok, key=lambda w: ok[w]["total_hvac_kwh"]), True
    return min(results, key=lambda w: results[w]["comfort_kelvin_hours"]), False


def verdict(rmse_c: float, tuned: dict, untuned: dict) -> dict:
    accurate = rmse_c <= MAX_RMSE_C
    better = (tuned["total_hvac_kwh"] < untuned["total_hvac_kwh"]
              and tuned["comfort_kelvin_hours"] <= untuned["comfort_kelvin_hours"])
    return {"accurate": accurate, "beats_rulebased": better, "keep": accurate and better}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--root", default=str(REPO_ROOT / "results" / "paper" / "mpc" / "tune"))
    p.add_argument("--rom", default=str(mpc.ROM_PATH))
    args = p.parse_args(argv)
    paper = config.load()["paper"]
    pairs = [(c, s) for c in paper["climates"] for s in paper["heldout_windows"]]
    jobs = [(c, s, subject, args.root, args.rom) for c, s in pairs for subject in (*REFERENCES, *WEIGHTS)]
    with ProcessPoolExecutor(args.workers) as pool:
        results = {job[:3]: r for job, r in zip(jobs, pool.map(run_one, jobs))}

    rom = Path(args.rom)
    doc = yaml.safe_load(rom.read_text())
    table = []
    for c, s in pairs:
        ref = {name: results[c, s, name] for name in REFERENCES}
        by_w = {w: results[c, s, w] for w in WEIGHTS}
        w, met = select(ref["rbc5zone"], by_w)
        model = doc["models"][c][s]
        model["w"] = w
        row = {"climate": c, "season": s, "validation_rmse_c": model["validation_rmse_c"], "w": w, "met_rbc5zone_comfort": met,
               **{f"{name}_{key}": r[field] for name, r in {**ref, "mpc": by_w[w]}.items()
                  for key, field in (("kwh", "total_hvac_kwh"), ("kh", "comfort_kelvin_hours"))},
               **verdict(model["validation_rmse_c"], by_w[w], ref["rulebased"])}
        table.append(row)
        print(f"{c} {s}: rmse {row['validation_rmse_c']:.3f}, w {w:g}{'' if met else ' (no w met RBC5Zone comfort)'}; "
              + ", ".join(f"{n} {row[n + '_kwh']:.1f} kWh {row[n + '_kh']:.1f} Kh" for n in (*REFERENCES, "mpc"))
              + f"; accurate {row['accurate']}, beats rulebased {row['beats_rulebased']}")
        print("   by w: " + ", ".join(f"{k:g}: {v['total_hvac_kwh']:.1f}/{v['comfort_kelvin_hours']:.1f}" for k, v in by_w.items()))
    rom.write_text(yaml.safe_dump(doc, sort_keys=False))
    (Path(args.root) / "verdict.json").write_text(json.dumps(table, indent=2) + "\n")
    print("verdict:", "keep" if all(r["keep"] for r in table) else "drop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
