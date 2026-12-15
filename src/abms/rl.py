"""Reinforcement-learning helpers for the Sinergym plant: observation features,
a guardrailed action-repeat wrapper and a controller that runs a saved policy.

One agent step is one 60-minute decision: the chosen setpoints are held for
four 15-minute plant steps and the plant rewards are summed.
"""

import json
import math
from datetime import datetime, timedelta
from pathlib import Path

import gymnasium as gym
import numpy as np

from abms import guardrails
from abms.controllers.base import Controller
from abms.sinergym_plant import STEP_MINUTES, WEEK_YEAR, record_from_obs
from abms.telemetry import ZONE_NAMES

LIMITS = guardrails.SINERGYM_5ZONE_LIMITS
REPEAT = 4
LOW = np.array([LIMITS.heating_min_c, LIMITS.cooling_min_c], dtype=np.float32)
HIGH = np.array([LIMITS.heating_max_c, LIMITS.cooling_max_c], dtype=np.float32)
N_FEATURES = 10
# Fixed scaling constants; interval kWh is for one 15-minute step.
OUTDOOR_MID_C, OUTDOOR_SPAN_C = 10.0, 15.0
INDOOR_MID_C, INDOOR_SPAN_C = 22.0, 5.0
KWH_SPAN = 3.0


def scale_setpoints(heating_c: float, cooling_c: float) -> list:
    return list(2.0 * (np.array([heating_c, cooling_c]) - LOW) / (HIGH - LOW) - 1.0)


def to_setpoints(action) -> tuple:
    """Action in [-1, 1]^2 to (heating_c, cooling_c) inside the plant limits."""
    unit = (np.clip(np.asarray(action, dtype=np.float64), -1.0, 1.0) + 1.0) / 2.0
    heating_c, cooling_c = LOW + unit * (HIGH - LOW)
    return float(heating_c), float(cooling_c)


def features(record: dict) -> np.ndarray:
    """Fixed-length vector from a telemetry record (the snapshot a controller gets)."""
    ts = datetime.fromisoformat(record["timestamp"])
    hour = 2.0 * math.pi * (ts.hour + ts.minute / 60.0) / 24.0
    temps = [record[f"zone_temp_c_{z}"] for z in ZONE_NAMES]
    occupied = [record[f"zone_occupant_count_{z}"] > 0 for z in ZONE_NAMES]
    vec = [
        math.sin(hour),
        math.cos(hour),
        float(ts.weekday() < 5),
        (record["outdoor_temp_c"] - OUTDOOR_MID_C) / OUTDOOR_SPAN_C,
        (sum(temps) / len(temps) - INDOOR_MID_C) / INDOOR_SPAN_C,
        sum(occupied) / len(occupied),
        *scale_setpoints(record["heating_setpoint_c"], record["cooling_setpoint_c"]),
        record["hvac_electricity_interval_kwh"] / KWH_SPAN,
        # Same dates as the reward's summer band (1 June to 30 September).
        float(6 <= ts.month <= 9),
    ]
    return np.array(vec, dtype=np.float32)


class GuardrailActionWrapper(gym.Wrapper):
    """Agent-level env over a Sinergym env built with the extra zone variables.
    Actions in [-1, 1]^2 pass through guardrails.validate with the plant limits
    (the same envelope the runner applies at evaluation), then are held for
    REPEAT plant steps. The observation is features(record)."""

    def __init__(self, env):
        super().__init__(env)
        self.action_space = gym.spaces.Box(-1.0, 1.0, (2,), np.float32)
        self.observation_space = gym.spaces.Box(-np.inf, np.inf, (N_FEATURES,), np.float32)
        self._names = env.unwrapped.observation_variables

    def _record(self, obs) -> dict:
        ts = datetime(WEEK_YEAR, 1, 1) + timedelta(minutes=STEP_MINUTES * (self._k + 1))
        return record_from_obs(dict(zip(self._names, obs)), ts, "train", "rl", 0.0)

    def reset(self, **kwargs):
        obs, info = self.env.reset(**kwargs)
        self._k = 0
        self._record_now = self._record(obs)
        self._prev = tuple(float(np.clip(self._record_now[k], lo, hi)) for k, lo, hi in (
            ("heating_setpoint_c", LIMITS.heating_min_c, LIMITS.heating_max_c),
            ("cooling_setpoint_c", LIMITS.cooling_min_c, LIMITS.cooling_max_c)))
        return features(self._record_now), info

    def step(self, action):
        occupied = any(self._record_now[f"zone_occupant_count_{z}"] > 0 for z in ZONE_NAMES)
        heating_c, cooling_c = to_setpoints(action)
        result = guardrails.validate(heating_c, cooling_c, prev_heating_c=self._prev[0], prev_cooling_c=self._prev[1],
                                     occupied=occupied, limits=LIMITS)
        self._prev = (result.heating_c, result.cooling_c)
        applied = np.clip(np.array(self._prev, dtype=np.float32), self.env.action_space.low, self.env.action_space.high)
        total, done = 0.0, False
        for _ in range(REPEAT):
            obs, reward, terminated, truncated, info = self.env.step(applied)
            self._k += 1
            total += float(reward)
            if terminated or truncated:
                done = True
                break
        self._record_now = self._record(obs)
        return features(self._record_now), total, terminated, truncated, info


class PolicyController(Controller):
    """Runs a saved SB3 policy as a controller. model_path is a model.zip with a
    config.json beside it naming the algorithm; tests pass model= directly."""

    actuates = True

    def __init__(self, model_path=None, model=None):
        if model is None:
            from stable_baselines3 import PPO, SAC

            path = Path(model_path)
            algo = json.loads((path.parent / "config.json").read_text())["algo"]
            model = {"ppo": PPO, "sac": SAC}[algo].load(str(path), device="cpu")
            self.name = algo
        self.model = model

    def decide(self, snapshot: dict):
        action, _ = self.model.predict(features(snapshot), deterministic=True)
        return to_setpoints(action)
