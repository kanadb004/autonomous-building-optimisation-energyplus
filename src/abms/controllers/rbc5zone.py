"""Sinergym's rule-based reference controller (ASHRAE 55 seasonal setpoints)."""

from datetime import datetime

from abms.controllers.base import Controller


class _ObsPassthrough:
    """RBC5Zone reads month and day through env.get_obs_dict."""

    @staticmethod
    def get_obs_dict(obs):
        return obs


class RBC5ZoneController(Controller):
    name = "rbc5zone"
    actuates = True
    # The reference is shown as-is, not clamped.
    bypass_guardrails = True

    def __init__(self):
        from sinergym.utils.controllers import RBC5Zone

        self._rbc = RBC5Zone(_ObsPassthrough())

    def decide(self, snapshot: dict):
        ts = datetime.fromisoformat(snapshot["timestamp"])
        heating_c, cooling_c = self._rbc.act({"month": ts.month, "day_of_month": ts.day})
        return float(heating_c), float(cooling_c)
