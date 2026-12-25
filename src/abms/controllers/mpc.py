"""Model predictive controller on a data-driven reduced-order model.

One linear regression per zone gives the next hour's temperature and one more
gives the next hour's HVAC kWh. Every decision holds each setpoint pair of a
grid over the horizon and returns the one with the lowest kWh + w * occupied K.h.
"""

import math
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import yaml

from abms import guardrails
from abms.controllers.base import Controller
from abms.telemetry import ZONE_NAMES

HORIZON_H = 5
# Share of the indoor-outdoor gap a zone drifts in an hour with the HVAC idle.
DRIFT = 0.1
FEATURES = ["1", "zone_temp", "outdoor_temp", "hour_sin", "hour_cos", "occupied_fraction", "heating_hinge", "cooling_hinge",
            "drifted_heating_hinge", "drifted_cooling_hinge"]
ROM_PATH = Path(__file__).resolve().parents[3] / "config" / "mpc_rom.yaml"


def features(temp, outdoor, hour, occupied, heating, cooling) -> np.ndarray:
    """The regressors on a new last axis. Arguments broadcast, hour is a scalar."""
    angle = 2 * math.pi * hour / 24
    drifted = temp + DRIFT * (outdoor - temp)  # a zone often ends the hour held at a setpoint
    parts = [1.0, temp, outdoor, math.sin(angle), math.cos(angle), occupied,
             np.maximum(0.0, heating - temp), np.maximum(0.0, temp - cooling),
             np.maximum(0.0, heating - drifted), np.maximum(0.0, drifted - cooling)]
    return np.stack(np.broadcast_arrays(*parts), axis=-1).astype(float)


def fit(x, y) -> np.ndarray:
    """Least squares coefficients of y on the rows of x."""
    return np.linalg.lstsq(np.asarray(x), np.asarray(y), rcond=None)[0]


def read_epw(path) -> dict:
    """Dry bulb temperature by (month, day, hour of day 0-23)."""
    rows = (line.split(",") for line in Path(path).read_text(errors="replace").splitlines()[8:])
    return {(int(r[1]), int(r[2]), int(r[3]) - 1): float(r[6]) for r in rows}


def nominal_epw(env_id: str) -> Path:
    """The weather file of a Sinergym environment, without its stochastic noise."""
    import gymnasium as gym
    import sinergym

    name = gym.spec(env_id).kwargs["weather_files"]
    return Path(sinergym.__file__).parent / "data" / "weather" / (name if isinstance(name, str) else name[0])


class MPCController(Controller):
    name = "mpc"

    def __init__(self, model: dict, weather: dict, bands: dict, w: float, limits=guardrails.SINERGYM_5ZONE_LIMITS):
        self.zones = np.array([model["zones"][z] for z in ZONE_NAMES])
        self.energy = np.array(model["energy"])
        self.occupancy = model["occupancy"]  # {weekday, weekend}: occupied fraction by hour
        self.weather, self.bands, self.w = weather, bands, w
        heat = np.arange(limits.heating_min_c, limits.heating_max_c + 1e-9, 1.0)
        cool = np.arange(limits.cooling_max_c, limits.cooling_min_c - 1e-9, -1.0)
        # Deepest setback first, so it wins when the model sees no difference.
        pairs = [(h, c) for h in heat for c in cool if c - h >= limits.min_deadband_c]
        self.heating, self.cooling = np.array(pairs).T

    def _occupied(self, ts: datetime) -> float:
        return self.occupancy["weekend" if ts.weekday() >= 5 else "weekday"][ts.hour]

    def _band(self, ts: datetime) -> dict:
        return self.bands["summer" if ts.month in self.bands["summer_months"] else "winter"]

    def decide(self, snapshot: dict):
        now = datetime.fromisoformat(snapshot["timestamp"])
        start = [float(snapshot[f"zone_temp_c_{z}"]) for z in ZONE_NAMES]
        temp = np.tile(start, (len(self.heating), 1))  # candidates x zones
        outdoor = float(snapshot["outdoor_temp_c"])
        occupied = sum(float(snapshot[f"zone_occupant_count_{z}"]) > 0 for z in ZONE_NAMES) / len(ZONE_NAMES)
        heating, cooling = self.heating[:, None], self.cooling[:, None]
        cost = np.zeros(len(self.heating))
        for step in range(HORIZON_H):
            ts = now + timedelta(hours=step)
            if step:
                outdoor = self.weather[(ts.month, ts.day, ts.hour)]
                occupied = self._occupied(ts)
            x = features(temp, outdoor, ts.hour + ts.minute / 60, occupied, heating, cooling)
            cost += np.maximum(0.0, x.mean(axis=1) @ self.energy)
            temp = np.einsum("nzf,zf->nz", x, self.zones)
            end = ts + timedelta(hours=1)
            if self._occupied(end) > 0:
                band = self._band(end)
                outside = np.maximum(0.0, np.maximum(band["min_c"] - temp, temp - band["max_c"]))
                cost += self.w * outside.sum(axis=1)
        best = int(np.argmin(cost))
        return float(self.heating[best]), float(self.cooling[best])


def load(climate: str, season: str, env_id: str, bands: dict, w: float | None = None, path=ROM_PATH) -> MPCController:
    """The controller for one climate and season; w defaults to the tuned one."""
    model = yaml.safe_load(Path(path).read_text())["models"][climate][season]
    return MPCController(model, read_epw(nominal_epw(env_id)), bands, model["w"] if w is None else w)
