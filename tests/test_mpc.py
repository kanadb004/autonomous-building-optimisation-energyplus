"""The MPC controller's model fit, setpoint search and limits (no EnergyPlus)."""

import sys
from pathlib import Path

import numpy as np

from abms import guardrails
from abms.controllers import mpc
from abms.telemetry import ZONE_NAMES

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "paper"))

import tune_mpc  # noqa: E402

BANDS = {"winter": {"min_c": 20.0, "max_c": 23.5}, "summer": {"min_c": 23.0, "max_c": 26.0}, "summer_months": [6, 7, 8, 9]}
WEATHER = {(1, 14, h): 0.0 for h in range(24)}


def toy_model(occupied: float, temp_coef=None) -> dict:
    """Temperature stays put unless a setpoint pushes it; energy is the push."""
    n = len(mpc.FEATURES)
    zone = [0.0] * n
    zone[1], zone[6], zone[7] = 1.0, 1.0, -1.0
    energy = [0.0] * n
    energy[6], energy[7] = 1.0, 1.0
    return {"zones": {z: temp_coef or zone for z in ZONE_NAMES}, "energy": energy,
            "occupancy": {"weekday": [occupied] * 24, "weekend": [occupied] * 24}}


def snapshot(temp: float, occupants: float) -> dict:
    out = {"timestamp": "1991-01-14T10:15:00", "outdoor_temp_c": 0.0}
    for z in ZONE_NAMES:
        out[f"zone_temp_c_{z}"] = temp
        out[f"zone_occupant_count_{z}"] = occupants
    return out


def test_fit_recovers_known_coefficients():
    rng = np.random.default_rng(0)
    x = np.array([mpc.features(rng.uniform(15, 28), rng.uniform(-10, 35), rng.uniform(0, 24), rng.random(),
                               rng.uniform(12, 23), rng.uniform(24, 30)) for _ in range(400)])
    true = np.arange(1, len(mpc.FEATURES) + 1) / 10
    assert np.allclose(mpc.fit(x, x @ true), true)


def test_features_broadcast_over_candidates_and_zones():
    x = mpc.features(np.full((4, 5), 18.0), 0.0, 6.0, 1.0, np.full((4, 1), 20.0), np.full((4, 1), 25.0))
    assert x.shape == (4, 5, len(mpc.FEATURES))
    assert x[0, 0, 6] == 2.0 and x[0, 0, 7] == 0.0
    assert np.isclose(x[0, 0, 8], 20.0 - (18.0 - mpc.DRIFT * 18.0))


def test_search_heats_a_cold_occupied_building_only_when_comfort_counts():
    cold = snapshot(16.0, 5.0)
    warm = mpc.MPCController(toy_model(1.0), WEATHER, BANDS, w=100.0).decide(cold)
    stingy = mpc.MPCController(toy_model(1.0), WEATHER, BANDS, w=0.0).decide(cold)
    assert warm[0] == 20.0
    assert stingy == (12.0, 30.0)


def test_search_sets_back_an_empty_building():
    assert mpc.MPCController(toy_model(0.0), WEATHER, BANDS, w=100.0).decide(snapshot(16.0, 0.0)) == (12.0, 30.0)


def test_decision_is_two_floats_inside_the_limits_with_the_deadband():
    lim = guardrails.SINERGYM_5ZONE_LIMITS
    controller = mpc.MPCController(toy_model(1.0), WEATHER, BANDS, w=1.0)
    for temp in (5.0, 21.0, 40.0):
        heating, cooling = controller.decide(snapshot(temp, 3.0))
        assert type(heating) is float and type(cooling) is float
        assert lim.heating_min_c <= heating <= lim.heating_max_c and lim.cooling_min_c <= cooling <= lim.cooling_max_c
        assert cooling - heating >= lim.min_deadband_c


def run(kwh, kelvin_hours):
    return {"total_hvac_kwh": kwh, "comfort_kelvin_hours": kelvin_hours}


def test_weight_is_the_cheapest_that_meets_the_reference_comfort():
    ref = run(100, 10)
    assert tune_mpc.select(ref, {1: run(80, 12), 2: run(90, 10), 3: run(95, 1)}) == (2, True)
    assert tune_mpc.select(ref, {1: run(80, 30), 2: run(90, 11)}) == (2, False)


def test_kept_only_if_accurate_and_better_than_the_rule_based_controller():
    assert tune_mpc.verdict(0.5, run(90, 5), run(100, 5))["keep"]
    assert not tune_mpc.verdict(0.6, run(90, 5), run(100, 5))["keep"]
    assert not tune_mpc.verdict(0.4, run(90, 6), run(100, 5))["keep"]
    assert not tune_mpc.verdict(0.4, run(100, 5), run(100, 5))["keep"]
