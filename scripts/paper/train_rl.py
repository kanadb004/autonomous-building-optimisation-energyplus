"""Train a PPO or SAC policy on full-year episodes of one climate.

Usage: ENERGYPLUS_DIR=$EPLUS_PATH PYTHONPATH=src:$EPLUS_PATH \
       python scripts/paper/train_rl.py --algo sac --climate mixed --steps 300000 [--seed 100]

--steps counts agent steps: 60-minute decisions, each held for 4 plant steps of 15
minutes (one year is 8,760 agent steps). Stable-Baselines3 defaults apply except
where config.json says otherwise. Writes model.zip, curve.csv (one row per
episode) and config.json under <out>/<algo>_<climate>/.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

TORCH_THREADS = 2
TRAIN_RUNPERIOD = (1, 1, 1991, 31, 12, 1991)
AGENT_STEPS_PER_YEAR = 8760


def build_model(algo: str, env, seed: int, learning_rate=None):
    from stable_baselines3 import PPO, SAC

    kwargs = {"seed": seed, "device": "cpu", "verbose": 0}
    if learning_rate is not None:
        kwargs["learning_rate"] = learning_rate
    return {"ppo": PPO, "sac": SAC}[algo]("MlpPolicy", env, **kwargs)


def plateau_change(rewards: list, lengths: list) -> float | None:
    """Relative change of mean episode reward between the episodes covering the last
    20% of training steps and those covering the 20% before; None if too short."""
    total = sum(lengths)
    cum, last, prev = 0, [], []
    for r, n in zip(rewards, lengths):
        cum += n
        if cum > 0.8 * total:
            last.append(r)
        elif cum > 0.6 * total:
            prev.append(r)
    if not last or not prev or sum(prev) == 0:
        return None
    return (sum(last) / len(last) - sum(prev) / len(prev)) / abs(sum(prev) / len(prev))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--algo", choices=["ppo", "sac"], required=True)
    p.add_argument("--climate", choices=["hot", "mixed", "cool"], required=True)
    p.add_argument("--steps", type=int, required=True)
    p.add_argument("--seed", type=int, default=100)
    p.add_argument("--learning-rate", type=float, help="override the library default")
    p.add_argument("--out", default=str(REPO_ROOT / "results" / "paper" / "rl"))
    p.add_argument("--name", help="folder name; default <algo>_<climate>")
    args = p.parse_args(argv)

    import torch
    import stable_baselines3
    from stable_baselines3.common.monitor import Monitor

    from abms import config
    from abms.rl import GuardrailActionWrapper, REPEAT
    from abms.sinergym_plant import make_env

    torch.set_num_threads(TORCH_THREADS)
    out = Path(args.out) / (args.name or f"{args.algo}_{args.climate}")
    if (out / "model.zip").exists():
        print(f"{out} is already trained")
        return 0
    out.mkdir(parents=True, exist_ok=True)
    env_id = config.load()["paper"]["climates"][args.climate]
    base_env = make_env(env_id, TRAIN_RUNPERIOD, out / "sinergym")
    fn = base_env.unwrapped.reward_fn
    reward = {"class": type(fn).__name__, "energy_weight": fn.W_energy, "lambda_energy": fn.lambda_energy,
              "lambda_temperature": fn.lambda_temp, "range_comfort_winter": fn.range_comfort_winter,
              "range_comfort_summer": fn.range_comfort_summer}
    env = Monitor(GuardrailActionWrapper(base_env), str(out / "curve"))
    model = build_model(args.algo, env, args.seed, args.learning_rate)
    t0 = time.monotonic()
    model.learn(total_timesteps=args.steps)
    wall = time.monotonic() - t0
    model.save(str(out / "model"))
    env.close()
    monitor = out / "curve.monitor.csv"
    if monitor.exists():
        monitor.replace(out / "curve.csv")
    lines = (out / "curve.csv").read_text().splitlines()[2:] if (out / "curve.csv").exists() else []
    rows = [line.split(",") for line in lines]
    rewards, lengths = [float(r[0]) for r in rows], [int(float(r[1])) for r in rows]
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True).stdout.strip()
    cfg = {
        "algo": args.algo, "climate": args.climate, "env_id": env_id, "seed": args.seed,
        "steps": args.steps, "steps_unit": f"agent steps: 60-minute decisions, each held for {REPEAT} plant steps of 15 minutes",
        "episode_agent_steps": AGENT_STEPS_PER_YEAR, "episodes": len(rewards),
        "learning_rate": args.learning_rate if args.learning_rate is not None else "library default",
        "library_defaults_except": {"device": "cpu", "torch_threads": TORCH_THREADS},
        "policy": "MlpPolicy", "reward": reward, "reward_note": "summed over the 4 held steps",
        "versions": {"stable_baselines3": stable_baselines3.__version__, "torch": torch.__version__},
        "git_sha": sha, "wall_s": round(wall, 1), "agent_steps_per_s": round(args.steps / wall, 2),
        "plateau_change": plateau_change(rewards, lengths),
        "hyperparameters": {k: getattr(model, k) for k in ("learning_rate", "gamma", "batch_size") if hasattr(model, k) and not callable(getattr(model, k))},
    }
    (out / "config.json").write_text(json.dumps(cfg, indent=2, default=str) + "\n")
    print(json.dumps({k: cfg[k] for k in ("steps", "wall_s", "agent_steps_per_s", "episodes", "plateau_change")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
