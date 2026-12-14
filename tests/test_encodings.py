import json

import pytest

from abms.encodings import ENCODINGS, encode

PAYLOAD = {
    "current_state": {
        "sim_datetime": "1991-01-14T08:00:00",
        "occupied": True,
        "outdoor_temp_c": -3.14159,
        "zones": {"SPACE1-1": {"temp_c": 21.123456, "occupant_count": 3.0, "pmv": -0.4321}},
        "note": None,
    },
    "goals_and_constraints": {"band": {"heat_floor": 20.0, "cool_ceiling": 23.5}, "forecast": [0.41, 0.39]},
    "recent_history": {
        "hourly": [
            {"hour": "1991-01-14T06:00", "mean_zone_temp_c": 20.987654, "occupied": False, "kwh": 0.5},
            {"hour": "1991-01-14T07:00", "mean_zone_temp_c": 21.222222, "occupied": True, "kwh": 1.25},
        ]
    },
}


def leaves(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from leaves(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from leaves(v)
    elif obj is not None and not isinstance(obj, bool):
        yield obj


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("precision", [None, 1])
def test_deterministic_and_complete(encoding, precision):
    a = encode(PAYLOAD, encoding, precision)
    assert a == encode(json.loads(json.dumps(PAYLOAD)), encoding, precision)
    for v in leaves(PAYLOAD):
        shown = str(round(v, precision) if precision is not None and isinstance(v, float) else v)
        assert shown in a, (encoding, precision, shown)


def test_json_encodings_round_trip():
    for enc in ("json_pretty", "json_compact", "raw"):
        assert json.loads(encode(PAYLOAD, enc)) == PAYLOAD
    assert encode(PAYLOAD, "raw") == encode(PAYLOAD, "json_pretty")
    assert "\n" not in encode(PAYLOAD, "json_compact") and ": " not in encode(PAYLOAD, "json_compact")


def test_precision_rounds_floats_only():
    out = json.loads(encode(PAYLOAD, "json_compact", 1))
    assert out["current_state"]["outdoor_temp_c"] == -3.1
    assert out["current_state"]["zones"]["SPACE1-1"]["occupant_count"] == 3.0
    assert out["current_state"]["sim_datetime"] == "1991-01-14T08:00:00"


def test_toon_writes_a_header_once_and_csv_rows():
    out = encode(PAYLOAD, "toon", 1)
    assert "hourly[2]{hour,mean_zone_temp_c,occupied,kwh}:" in out
    assert out.count("mean_zone_temp_c") == 1
    assert "1991-01-14T07:00,21.2,true,1.2" in out or "1991-01-14T07:00,21.2,true,1.25" in out
    assert "occupied: true" in out and "note: null" in out


def test_markdown_has_a_table_per_row_list():
    out = encode(PAYLOAD, "markdown")
    assert "| hour | mean_zone_temp_c | occupied | kwh |" in out
    assert "- outdoor_temp_c: -3.14159" in out


def test_unknown_encoding():
    with pytest.raises(ValueError):
        encode(PAYLOAD, "yaml")


def test_raw_history_returns_the_timestep_rows():
    import asyncio

    from abms.datastore import SharedState
    from abms.decision_handshake import DecisionHandshake
    from abms.mcp_server import build_server
    from abms.telemetry import ZONE_NAMES

    store = SharedState()
    for i in range(16):
        r = {"timestamp": f"1991-01-14T{i // 4:02d}:{(i % 4) * 15:02d}:00", "run_id": "t", "mode": "mcp",
             "outdoor_temp_c": 1.0, "heating_setpoint_c": 20.0, "cooling_setpoint_c": 24.0,
             "hvac_electricity_interval_kwh": 0.1, "hvac_electricity_cumulative_kwh": 0.1 * i,
             "hvac_gas_interval_kwh": 0.0, "hvac_gas_cumulative_kwh": 0.0}
        for z in ZONE_NAMES:
            r[f"zone_temp_c_{z}"] = 21.0
            r[f"zone_occupant_count_{z}"] = 0.0
        store.update(r)
    server = build_server(store, DecisionHandshake(timeout_s=1), 60)

    def call(**args):
        res = asyncio.run(server.call_tool("get_recent_history", args))
        return res[1] if isinstance(res, tuple) else json.loads(res[0].text)

    rows = call(hours=2, raw=True)["rows"]
    assert len(rows) == 8 and "run_id" not in rows[0] and rows[-1]["timestamp"] == "1991-01-14T03:45:00"
    assert len(call(hours=2)["hourly"]) == 2
