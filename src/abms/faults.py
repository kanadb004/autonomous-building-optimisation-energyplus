"""Seeded faults for the MCP tools, independent of the model.

Every injection is appended to faults.jsonl in the output directory.
"""

import json
import random
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

NOT_SENSOR = ("timestamp", "run_id", "mode")


@dataclass
class FaultConfig:
    latency_s: float = 0.0
    timeout_p: float = 0.0
    malformed_p: float = 0.0
    stale_p: float = 0.0
    stale_hours: float = 2
    seed: int = 0

    def active(self) -> bool:
        return any((self.latency_s, self.timeout_p, self.malformed_p, self.stale_p))

    def as_dict(self) -> dict:
        return asdict(self)


class FaultInjector:
    def __init__(self, config: FaultConfig, output_dir=None):
        self.config = config
        # One stream per fault type, so retried reads do not shift the write draws.
        self._rng = {k: random.Random(f"{config.seed}:{k}") for k in ("timeout", "malformed", "stale")}
        self.path = Path(output_dir) / "faults.jsonl" if output_dir else None
        if self.path:
            self.path.unlink(missing_ok=True)

    def log(self, kind: str, sim_datetime: str | None, injected_s: float = 0.0) -> None:
        if self.path:
            line = {"sim_datetime": sim_datetime, "kind": kind, "injected_s": round(injected_s, 3)}
            with self.path.open("a") as f:
                f.write(json.dumps(line) + "\n")

    def before_write(self, sim_datetime: str | None = None) -> bool:
        """True if the write is dropped. Otherwise waits latency_s."""
        if self._rng["timeout"].random() < self.config.timeout_p:
            return True
        if self.config.latency_s > 0:
            time.sleep(self.config.latency_s)
            self.log("latency", sim_datetime, self.config.latency_s)
        return False

    def maybe_malform(self, payload: dict, sim_datetime: str | None = None) -> dict:
        if self._rng["malformed"].random() >= self.config.malformed_p:
            return payload
        self.log("malformed", sim_datetime)
        return {k: v for k, v in payload.items() if k not in ("zones", "current_power")}

    def maybe_stale(self, latest: dict, history: list, sim_datetime: str | None = None) -> dict:
        """Sensor fields from the record stale_hours earlier; the timestamp stays current."""
        if self._rng["stale"].random() >= self.config.stale_p:
            return latest
        cutoff = _hours_before(latest["timestamp"], self.config.stale_hours)
        old = [r for r in history if r["timestamp"] <= cutoff]
        if not old:
            return latest
        self.log("stale", sim_datetime)
        return {**latest, **{k: v for k, v in old[-1].items() if k not in NOT_SENSOR}}


def _hours_before(stamp: str, hours: float) -> str:
    return (datetime.fromisoformat(stamp) - timedelta(hours=hours)).isoformat()
