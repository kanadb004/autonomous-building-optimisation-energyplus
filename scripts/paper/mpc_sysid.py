"""Fit the reduced-order model of the MPC controller, per climate and season.

`fit` runs one week of random hourly setpoints per climate and season, fits the
regressions and writes config/mpc_rom.yaml. `validate` runs the same excitation
on a held-out week and adds the one-hour-ahead temperature RMSE.

Usage: ENERGYPLUS_DIR=$EPLUS_PATH PYTHONPATH=src:$EPLUS_PATH \
       python scripts/paper/mpc_sysid.py fit|validate [--workers 6] [--root DIR]

A week that is already on disk is not run again.
"""

import argparse
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from abms import config, guardrails, metrics  # noqa: E402
from abms.controllers import mpc  # noqa: E402
from abms.controllers.base import Controller  # noqa: E402
from abms.telemetry import ZONE_NAMES  # noqa: E402

# The validation weeks are the tuning weeks; neither touches the test weeks.
FIT = {"seed": 98, "windows": {"winter": [2, 4, 2, 10], "summer": [8, 4, 8, 10]}}
VALIDATION = {"seed": 99, "windows": {"winter": [2, 11, 2, 17], "summer": [8, 11, 8, 17]}}
STEPS_PER_HOUR = 4


class RandomSetpoints(Controller):
    """A new random setpoint pair at every decision, inside the plant limits."""

    name = "sysid_random"
    bypass_guardrails = True  # the max-step and comfort rules would narrow the excitation

    def __init__(self, seed: int, limits=guardrails.SINERGYM_5ZONE_LIMITS):
        self.rng = np.random.default_rng(seed)
        self.limits = limits

    def decide(self, snapshot: dict):
        lim = self.limits
        heating = self.rng.uniform(lim.heating_min_c, lim.heating_max_c)
        cooling = self.rng.uniform(max(lim.cooling_min_c, heating + lim.min_deadband_c), lim.cooling_max_c)
        return float(heating), float(cooling)


def run_week(job: tuple) -> Path:
    """One excitation week; returns its telemetry file."""
    climate, season, split, root = job
    from abms import orchestrator
    from abms.sinergym_plant import runperiod_for_window

    cell = Path(root) / split / f"{climate}_{season}"
    done = cell / "telemetry.csv"
    if done.exists():
        return done
    shutil.rmtree(cell, ignore_errors=True)
    cell.mkdir(parents=True)
    spec = FIT if split == "fit" else VALIDATION
    paper = config.load()["paper"]
    run_dir = orchestrator.run_single(
        "sysid", cell, f"sysid_{split}_{climate}_{season}", plant="sinergym", controller=RandomSetpoints(spec["seed"]),
        decision_interval_minutes=paper["decision_interval_minutes"], env_id=paper["climates"][climate],
        seed=spec["seed"], runperiod=runperiod_for_window(spec["windows"][season]),
    )
    shutil.move(run_dir / "decisions.jsonl", cell / "decisions.jsonl")
    shutil.move(run_dir / "telemetry.csv", done)
    shutil.rmtree(run_dir)
    return done


def hourly_samples(rows: list) -> list:
    """One sample per decision that has a full hour after it: the features at the
    decision, the zone temperatures an hour later and the HVAC kWh in between."""
    out = []
    for i in range(0, len(rows) - STEPS_PER_HOUR, STEPS_PER_HOUR):
        now, hour = rows[i], rows[i + 1: i + 1 + STEPS_PER_HOUR]
        ts = datetime.fromisoformat(now["timestamp"])
        temps = np.array([float(now[f"zone_temp_c_{z}"]) for z in ZONE_NAMES])
        occupied = sum(float(now[f"zone_occupant_count_{z}"]) > 0 for z in ZONE_NAMES) / len(ZONE_NAMES)
        x = mpc.features(temps, float(now["outdoor_temp_c"]), ts.hour + ts.minute / 60, occupied,
                         float(hour[0]["heating_setpoint_c"]), float(hour[0]["cooling_setpoint_c"]))
        out.append({"ts": ts, "x": x, "occupied": occupied,
                    "next": np.array([float(hour[-1][f"zone_temp_c_{z}"]) for z in ZONE_NAMES]),
                    "kwh": sum(float(r["hvac_electricity_interval_kwh"]) for r in hour)})
    return out


def occupancy_table(samples: list) -> dict:
    """Mean occupied fraction by hour, for weekdays and weekends."""
    out = {}
    for name, weekend in (("weekday", False), ("weekend", True)):
        out[name] = [round(float(np.mean([s["occupied"] for s in samples
                                          if s["ts"].hour == h and (s["ts"].weekday() >= 5) == weekend])), 3) for h in range(24)]
    return out


def fit_model(samples: list) -> dict:
    x = np.array([s["x"] for s in samples])  # samples x zones x features
    nxt = np.array([s["next"] for s in samples])
    zones = {z: mpc.fit(x[:, i], nxt[:, i]).tolist() for i, z in enumerate(ZONE_NAMES)}
    energy = mpc.fit(x.mean(axis=1), [s["kwh"] for s in samples]).tolist()
    return {"zones": zones, "energy": energy, "occupancy": occupancy_table(samples)}


def errors(model: dict, samples: list) -> dict:
    """RMSE of the one-hour-ahead temperatures (all zones, and each zone) and of
    the hourly kWh."""
    x = np.array([s["x"] for s in samples])
    coef = np.array([model["zones"][z] for z in ZONE_NAMES])
    diff = np.einsum("nzf,zf->nz", x, coef) - np.array([s["next"] for s in samples])
    kwh = np.maximum(0.0, x.mean(axis=1) @ np.array(model["energy"])) - np.array([s["kwh"] for s in samples])
    return {"temp_rmse_c": float(np.sqrt(np.mean(diff**2))),
            "zone_rmse_c": {z: round(float(np.sqrt(np.mean(diff[:, i] ** 2))), 4) for i, z in enumerate(ZONE_NAMES)},
            "kwh_rmse": float(np.sqrt(np.mean(kwh**2))), "samples": len(samples)}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=["fit", "validate"])
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--root", default=str(REPO_ROOT / "results" / "paper" / "mpc" / "sysid"))
    p.add_argument("--out", default=str(mpc.ROM_PATH))
    args = p.parse_args(argv)
    paper = config.load()["paper"]
    split = "fit" if args.step == "fit" else "validation"
    jobs = [(c, s, split, args.root) for c in paper["climates"] for s in FIT["windows"]]
    with ProcessPoolExecutor(args.workers) as pool:
        files = list(pool.map(run_week, jobs))
    out = Path(args.out)
    if args.step == "fit":
        doc = {"features": mpc.FEATURES, "fit": FIT, "validation": VALIDATION, "models": {}}
    else:
        doc = yaml.safe_load(out.read_text())
    for (climate, season, _, _), path in zip(jobs, files):
        samples = hourly_samples(metrics.load_telemetry(path))
        if args.step == "fit":
            model = fit_model(samples)
            doc["models"].setdefault(climate, {})[season] = model
        else:
            model = doc["models"][climate][season]
        got = errors(model, samples)
        key = "fit_rmse_c" if args.step == "fit" else "validation_rmse_c"
        model[key] = round(got["temp_rmse_c"], 4)
        print(f"{args.step} {climate} {season}: temp RMSE {got['temp_rmse_c']:.3f} C (zones {got['zone_rmse_c']}), "
              f"kWh RMSE {got['kwh_rmse']:.3f}, {got['samples']} hours", flush=True)
    out.write_text(yaml.safe_dump(doc, sort_keys=False))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
