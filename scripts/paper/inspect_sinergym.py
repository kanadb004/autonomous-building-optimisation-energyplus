"""Reproducible probe of the Sinergym 5zone plant on EnergyPlus 25.1.

Usage: EPLUS_PATH=~/Applications/EnergyPlus-25-1-0 PYTHONPATH=$EPLUS_PATH \
       python scripts/paper/inspect_sinergym.py [--week]
"""
import argparse
import glob
import os
import tempfile

import sys

# Sinergym fixes its workspace root at import time, so choose the directory first.
_out = sys.argv[sys.argv.index("--outdir") + 1] if "--outdir" in sys.argv else tempfile.mkdtemp(prefix="sinergym_probe_")
os.chdir(_out)

import gymnasium as gym  # noqa: E402
import numpy as np  # noqa: E402

import sinergym  # noqa: E402,F401  (registers the environments)
from sinergym.utils.controllers import RBC5Zone  # noqa: E402

ZONES = ["SPACE1-1", "SPACE2-1", "SPACE3-1", "SPACE4-1", "SPACE5-1"]
CLIMATES = ["hot", "mixed", "cool"]
WEEK = {"runperiod": (1, 7, 1991, 7, 7, 1991), "timesteps_per_hour": 4}


def extra_variables(base):
    """Add per-zone temperature and occupancy to the default variable map."""
    out = {k: v for k, v in base.items() if k not in ("air_temperature", "people_occupant")}
    for i, z in enumerate(ZONES, 1):
        out[f"temp_z{i}"] = ("Zone Air Temperature", z)
        out[f"occ_z{i}"] = ("Zone People Occupant Count", z)
    return out


def make(climate, **kw):
    return gym.make(f"Eplus-5zone-{climate}-continuous-stochastic-v1", **kw)


def describe(climate):
    env = make(climate)
    u = env.unwrapped
    print(f"== {climate} ==")
    print("action space:", env.action_space)
    print("action variables:", u.action_variables)
    print("observation variables:", u.observation_variables)
    print("meters:", u.meters)
    print("runperiod:", u.runperiod, "steps/episode:", u.timestep_per_episode)
    print("weather variability:", u.default_options.get("weather_variability"))
    print("workspace:", u.workspace_path)
    rbc = RBC5Zone(env)
    print("RBC5Zone setpoints summer/winter:", rbc.setpoints_summer, rbc.setpoints_winter)
    env.close()


def extended(climate, **kw):
    base = make(climate).unwrapped.variables
    reward_kwargs = {
        **gym.spec(f"Eplus-5zone-{climate}-continuous-stochastic-v1").kwargs["reward_kwargs"],
        "temperature_variables": [f"temp_z{i}" for i in range(1, 6)],
        "energy_variables": ["HVAC_electricity_demand_rate"],
        "range_comfort_winter": (20.0, 23.5),
        "range_comfort_summer": (23.0, 26.0),
    }
    return make(climate, variables=extra_variables(base), reward_kwargs=reward_kwargs, **kw)


def week_check(climate, action):
    env = extended(climate, building_config=WEEK)
    u = env.unwrapped
    obs, _ = env.reset(seed=1)
    names = u.observation_variables
    print("extended obs:", names)
    meter, readback, n = [], [], 0
    done = False
    while not done:
        obs, _, term, trunc, _ = env.step(np.array(action, dtype=np.float32))
        d = dict(zip(names, obs))
        meter.append(d["total_electricity_HVAC"])
        readback.append((d["heating_setpoint"], d["cooling_setpoint"]))
        n += 1
        done = term or trunc
    ws = u.workspace_path
    env.close()
    mtr = glob.glob(os.path.join(ws, "**", "eplusout.mtr"), recursive=True)[-1]
    vals, mid, in_data = [], None, False
    with open(mtr) as f:
        for line in f:
            if line.startswith("End of Data Dictionary"):
                in_data = True
            elif not in_data and "Electricity:HVAC [J] !TimeStep" in line:
                mid = line.split(",")[0]
            elif in_data and mid and line.startswith(mid + ","):
                vals.append(float(line.split(",")[1]))
    vals = np.array(vals)
    meter = np.array(meter, dtype=float)
    print("steps:", n, "mtr records:", len(vals))
    print("meter first3:", meter[:3], "mtr first3:", vals[:3])
    print("sum obs:", meter.sum(), "sum mtr:", vals.sum())
    print("reset obs consumed record 0; obs[t] == mtr[t+1] for t < n-1:",
          np.allclose(meter[:-1], vals[1:], rtol=1e-6))
    print("last obs vs last mtr record:", meter[-1], vals[-1])
    print("sum obs[:-1] vs sum mtr[1:], rel diff:",
          abs(meter[:-1].sum() - vals[1:].sum()) / vals[1:].sum())
    print("setpoint readback last:", readback[-1], "action:", action)


def clip_check(climate):
    env = make(climate)
    env.reset(seed=1)
    try:
        env.step(np.array([50.0, -10.0], dtype=np.float32))
        print("out-of-space action: accepted (no raise)")
    except Exception as e:  # noqa: BLE001
        print("out-of-space action raised:", type(e).__name__, e)
    env.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--week", action="store_true", help="1-week constant-action energy check")
    ap.add_argument("--outdir", default=None, help="Sinergym writes its workspace folders to the cwd")
    args = ap.parse_args()
    for c in CLIMATES:
        describe(c)
    clip_check("hot")
    if args.week:
        week_check("hot", [20.0, 26.0])
