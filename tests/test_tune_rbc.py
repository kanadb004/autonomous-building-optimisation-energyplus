"""Selection rule of the rule-based search; the runs themselves are not exercised."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "paper"))

import tune_rbc  # noqa: E402


def result(kwh, kh, label):
    return {"params": {"occupied_heat_c": label}, "total_hvac_kwh": kwh, "comfort_kelvin_hours": kh}


def test_grid_has_108_combinations_inside_the_limits():
    from abms import guardrails

    grid = tune_rbc.combos()
    assert len(grid) == 108 and len({tuple(c.values()) for c in grid}) == 108
    lim = guardrails.SINERGYM_5ZONE_LIMITS
    assert all(lim.heating_min_c <= c["occupied_heat_c"] <= lim.heating_max_c for c in grid)
    assert all(lim.cooling_min_c <= c["unoccupied_cool_c"] <= lim.cooling_max_c for c in grid)
    assert len(tune_rbc.combos(5)) == 5


def test_select_picks_the_cheapest_combination_no_less_comfortable_than_the_reference():
    ref = {"total_hvac_kwh": 100.0, "comfort_kelvin_hours": 10.0}
    got = tune_rbc.select(ref, [result(90.0, 12.0, 1), result(95.0, 10.0, 2), result(97.0, 3.0, 3)], "winter")
    assert got["source"] == "search" and got["setpoints"] == {"occupied_heat_c": 2} and got["combos_meeting_comfort"] == 2


def test_select_keeps_the_reference_setpoints_when_no_combination_is_cheaper():
    ref = {"total_hvac_kwh": 100.0, "comfort_kelvin_hours": 10.0}
    got = tune_rbc.select(ref, [result(105.0, 8.0, 1), result(100.0, 9.0, 2)], "summer")
    assert got["source"] == "rbc5zone" and got["combos_meeting_comfort"] == 2


def test_grid_includes_an_unoccupied_heating_setpoint_of_20():
    assert 20.0 in tune_rbc.GRID["unoccupied_heat_c"]


def test_select_falls_back_to_the_reference_setpoints_when_none_qualifies():
    ref = {"total_hvac_kwh": 100.0, "comfort_kelvin_hours": 1.0}
    got = tune_rbc.select(ref, [result(80.0, 5.0, 1)], "summer")
    assert got["source"] == "rbc5zone" and got["combos_meeting_comfort"] == 0
    assert got["setpoints"] == {"occupied_heat_c": 23.0, "occupied_cool_c": 26.0, "unoccupied_heat_c": 23.0, "unoccupied_cool_c": 26.0}
