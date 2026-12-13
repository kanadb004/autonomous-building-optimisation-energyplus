"""record_from_obs on a hand-made observation; no Sinergym or EnergyPlus needed."""

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from abms.sinergym_plant import record_from_obs, runperiod_for_window  # noqa: E402
from abms.telemetry import FIELDNAMES, ZONE_NAMES  # noqa: E402


def make_obs(**over):
    obs = {
        "outdoor_temperature": -4.5,
        "heating_setpoint": 20.0,
        "cooling_setpoint": 23.5,
        "total_electricity_HVAC": 7.2e6,  # J in the interval = 2 kWh
    }
    for i in range(1, 6):
        obs[f"temp_z{i}"] = 20.0 + i
        obs[f"occ_z{i}"] = float(i % 2)
    obs.update(over)
    return obs


def test_record_has_exactly_the_telemetry_columns():
    rec = record_from_obs(make_obs(), datetime(1991, 1, 14, 0, 15), "r", "m", 0.0)
    assert set(rec) == set(FIELDNAMES)


def test_energy_conversion_and_cumulative():
    rec = record_from_obs(make_obs(), datetime(1991, 1, 14, 0, 15), "r", "m", 10.0)
    assert rec["hvac_electricity_interval_kwh"] == 2.0
    assert rec["hvac_electricity_cumulative_kwh"] == 12.0
    assert rec["hvac_gas_interval_kwh"] == 0.0
    assert rec["hvac_gas_cumulative_kwh"] == 0.0


def test_zone_mapping_and_fields():
    rec = record_from_obs(make_obs(), datetime(1991, 1, 14, 0, 15), "r", "m", 0.0)
    assert rec["timestamp"] == "1991-01-14T00:15:00"
    assert rec["run_id"] == "r" and rec["mode"] == "m"
    assert rec["outdoor_temp_c"] == -4.5
    assert (rec["heating_setpoint_c"], rec["cooling_setpoint_c"]) == (20.0, 23.5)
    for i, z in enumerate(ZONE_NAMES, 1):
        assert rec[f"zone_temp_c_{z}"] == 20.0 + i
        assert rec[f"zone_occupant_count_{z}"] == float(i % 2)


def test_runperiod_for_window():
    assert runperiod_for_window([1, 14, 1, 20]) == (14, 1, 1991, 20, 1, 1991)
