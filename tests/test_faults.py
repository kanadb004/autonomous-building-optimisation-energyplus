import asyncio
import json
import threading
import time

import pytest

from abms import mcp_server
from abms.datastore import SharedState
from abms.decision_handshake import DecisionHandshake
from abms.faults import FaultConfig, FaultInjector
from abms.telemetry import ZONE_NAMES


def record(hour: int, temp: float = 21.0) -> dict:
    row = {
        "timestamp": f"2025-01-14T{hour:02d}:00:00",
        "run_id": "r",
        "mode": "mcp",
        "outdoor_temp_c": -3.0,
        "heating_setpoint_c": 20.0,
        "cooling_setpoint_c": 26.0,
        "hvac_electricity_interval_kwh": 1.0,
        "hvac_gas_interval_kwh": 0.5,
    }
    for z in ZONE_NAMES:
        row[f"zone_temp_c_{z}"] = temp + hour * 0.1
        row[f"zone_occupant_count_{z}"] = 1
    return row


def sequence(cfg: FaultConfig, n: int = 200) -> list:
    inj = FaultInjector(cfg)
    history = [record(h) for h in range(10)]
    out = []
    for _ in range(n):
        out.append(inj.before_write())
        out.append("zones" in inj.maybe_malform({"zones": 1, "current_power": 2, "x": 3}))
        out.append(inj.maybe_stale(history[-1], history)["zone_temp_c_" + ZONE_NAMES[0]])
    return out


def test_same_seed_same_sequence():
    cfg = FaultConfig(timeout_p=0.3, malformed_p=0.3, stale_p=0.3, seed=5)
    assert sequence(cfg) == sequence(cfg)
    assert sequence(cfg) != sequence(FaultConfig(timeout_p=0.3, malformed_p=0.3, stale_p=0.3, seed=6))


def test_probabilities_over_10k_draws():
    inj = FaultInjector(FaultConfig(timeout_p=0.2, malformed_p=0.1, stale_p=0.35, seed=1))
    history = [record(h) for h in range(10)]
    n = 10_000
    drops = sum(inj.before_write() for _ in range(n))
    bad = sum("zones" not in inj.maybe_malform({"zones": 1, "current_power": 2}) for _ in range(n))
    old = sum(inj.maybe_stale(history[-1], history) is not history[-1] for _ in range(n))
    assert abs(drops / n - 0.2) < 0.02
    assert abs(bad / n - 0.1) < 0.02
    assert abs(old / n - 0.35) < 0.02


def test_zero_probability_never_fires():
    inj = FaultInjector(FaultConfig())
    history = [record(h) for h in range(10)]
    assert not any(inj.before_write() for _ in range(1000))
    assert all(inj.maybe_stale(history[-1], history) is history[-1] for _ in range(1000))


def test_malformed_payload_shape():
    inj = FaultInjector(FaultConfig(malformed_p=1.0))
    out = inj.maybe_malform({"zones": {}, "current_power": {}, "sim_datetime": "t", "awaiting_decision": True})
    assert set(out) == {"sim_datetime", "awaiting_decision"}


def test_stale_payload_shape():
    inj = FaultInjector(FaultConfig(stale_p=1.0, stale_hours=2))
    history = [record(h) for h in range(10)]
    out = inj.maybe_stale(history[-1], history)
    assert out["timestamp"] == history[-1]["timestamp"]
    assert out["zone_temp_c_" + ZONE_NAMES[0]] == history[7]["zone_temp_c_" + ZONE_NAMES[0]]
    assert set(out) == set(history[-1]) and out["run_id"] == "r"
    # Not enough history for the lag: the latest record is returned as is.
    assert inj.maybe_stale(history[1], history[:2]) is history[1]


def test_faults_are_logged(tmp_path):
    inj = FaultInjector(FaultConfig(timeout_p=1.0, malformed_p=1.0, latency_s=0.01), tmp_path)
    inj.maybe_malform({"zones": 1}, "2025-01-14T05:00:00")
    inj.log("timeout", "2025-01-14T06:00:00", 1.5)
    lines = [json.loads(x) for x in (tmp_path / "faults.jsonl").read_text().splitlines()]
    assert [(x["kind"], x["injected_s"]) for x in lines] == [("malformed", 0.0), ("timeout", 1.5)]
    assert lines[0]["sim_datetime"] == "2025-01-14T05:00:00"


def call(mcp, tool, args=None):
    result = asyncio.run(mcp.call_tool(tool, args or {}))
    return result[1] if isinstance(result, tuple) else json.loads(result[0].text)


def serve(tmp_path, cfg, timeout_s):
    store = SharedState()
    for h in range(8):
        store.update(record(h))
    handshake = DecisionHandshake(timeout_s=timeout_s)
    inj = FaultInjector(cfg, tmp_path)
    mcp = mcp_server.build_server(store, handshake, 60, None, injector=inj)
    return mcp, handshake


@pytest.fixture(autouse=True)
def short_confirmation(monkeypatch):
    # Nothing publishes the applied result in these tests.
    monkeypatch.setattr(mcp_server, "APPLIED_RESULT_TIMEOUT_S", 0.2)


def sim_decision(handshake, out):
    out.append(handshake.request_decision({"timestamp": "2025-01-14T07:00:00"}, lambda: (12.8, 30.0)))
    if handshake.last_source:
        out.append(handshake.last_source)


def test_state_read_faults_only_while_awaiting(tmp_path):
    mcp, handshake = serve(tmp_path, FaultConfig(malformed_p=1.0), 5)
    assert "zones" in call(mcp, "get_building_state")
    out = []
    t = threading.Thread(target=sim_decision, args=(handshake, out))
    t.start()
    time.sleep(0.2)
    assert "zones" not in call(mcp, "get_building_state")
    res = call(mcp, "set_zone_setpoints", {"heating_c": 20, "cooling_c": 25})
    t.join()
    assert out[1] == "client" and res["accepted"] is True


def test_dropped_write_lets_the_deadline_fire(tmp_path):
    mcp, handshake = serve(tmp_path, FaultConfig(timeout_p=1.0), 0.5)
    out = []
    t = threading.Thread(target=sim_decision, args=(handshake, out))
    t.start()
    time.sleep(0.1)
    res = call(mcp, "set_zone_setpoints", {"heating_c": 20, "cooling_c": 25})
    t.join()
    assert res == {"accepted": False, "reason": "timeout"}
    assert out == [(12.8, 30.0), "deadline_fallback"]
    line = json.loads((tmp_path / "faults.jsonl").read_text())
    assert line["kind"] == "timeout" and line["injected_s"] >= 0.3


def test_write_delayed_past_the_deadline_is_late(tmp_path):
    mcp, handshake = serve(tmp_path, FaultConfig(latency_s=0.8), 0.3)
    out = []
    t = threading.Thread(target=sim_decision, args=(handshake, out))
    t.start()
    time.sleep(0.05)
    res = call(mcp, "set_zone_setpoints", {"heating_c": 20, "cooling_c": 25})
    t.join()
    assert res == {"accepted": False, "reason": "late"}
    assert out[1] == "deadline_fallback"


def test_write_delayed_below_the_deadline_goes_through(tmp_path):
    mcp, handshake = serve(tmp_path, FaultConfig(latency_s=0.2), 5)
    out = []
    t = threading.Thread(target=sim_decision, args=(handshake, out))
    t.start()
    time.sleep(0.05)
    res = call(mcp, "set_zone_setpoints", {"heating_c": 20, "cooling_c": 25})
    t.join()
    assert out[1] == "client" and res["accepted"] is True
