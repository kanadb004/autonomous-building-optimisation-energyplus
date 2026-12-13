import asyncio
import threading
import types

import pytest

from abms import agent_runner
from abms.agent_runner import NativeToolCallError, ReadFailure, ToolCallError
from abms.controllers.llm_agent import new_stats
from abms.decision_handshake import DecisionHandshake

OPTIONS = {"temperature": 0.2, "num_ctx": 8192}
TOOLS = [{"function": {"name": "get_building_state"}}, {"function": {"name": "set_zone_setpoints"}}]


def result(content=None, error=False):
    return types.SimpleNamespace(isError=error, structuredContent=content, content=[types.SimpleNamespace(text="boom")])


class StubSession:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def call_tool(self, tool, arguments):
        self.calls.append(tool)
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class StubOllama:
    def __init__(self, messages):
        self.messages = list(messages)

    def chat(self, **kwargs):
        m = self.messages.pop(0)
        if isinstance(m, Exception):
            raise m
        return {"message": m, "prompt_eval_count": 10, "eval_count": 2}


def call(name, **arguments):
    return {"function": {"name": name, "arguments": arguments}}


def run_native(session, ollama, **kw):
    stats = new_stats()
    coro = agent_runner.run_native_decision(session, TOOLS, ollama, "m", OPTIONS, "sys", stats, **kw)
    return asyncio.run(coro), stats


def kind_of(session, messages, **kw):
    with pytest.raises(NativeToolCallError) as e:
        run_native(session, StubOllama(messages), **kw)
    return e.value.kind


def test_native_error_kinds():
    assert kind_of(StubSession([]), [{"content": "hi"}]) == "no_tool_call"
    assert kind_of(StubSession([]), [{"tool_calls": [call("nope")]}]) == "unknown_tool"
    assert kind_of(StubSession([]), [{"tool_calls": [call("set_zone_setpoints", heating_c="hot")]}]) == "invalid_args"
    assert kind_of(StubSession([]), [RuntimeError("down")]) == "chat_error"
    bad = [{"tool_calls": [call("set_zone_setpoints", heating_c=21, cooling_c=24)]}]
    assert kind_of(StubSession([result(error=True)]), bad) == "tool_error"
    assert kind_of(StubSession([result({"accepted": False, "reason": "late"})]), bad) == "rejected"
    read = [{"tool_calls": [call("get_building_state")]}] * 2
    assert kind_of(StubSession([result({"a": 1})] * 2), read, max_rounds=2) == "round_cap"


def test_native_success_records_stats():
    ok = result({"accepted": True, "applied": {"heating_c": 21, "cooling_c": 24}})
    msgs = [{"tool_calls": [call("set_zone_setpoints", heating_c=21, cooling_c=24, reasoning="r")]}]
    out, stats = run_native(StubSession([ok]), StubOllama(msgs))
    assert out["heating_c"] == 21 and out["reasoning"] == "r"
    assert stats["llm_calls"] == 1 and stats["usage"]["prompt_eval_count"] == 10
    assert stats["calls"][0]["messages"][0]["role"] == "system"


def test_read_retries_once_then_fails():
    good = {"sim_datetime": "x", "awaiting_decision": False}
    session = StubSession([result({"junk": 1}), result(good)])
    out = asyncio.run(agent_runner._read(session, "get_building_state", ("sim_datetime", "awaiting_decision")))
    assert out == good and len(session.calls) == 2

    session = StubSession([result(error=True), ValueError("x")])
    with pytest.raises(ReadFailure):
        asyncio.run(agent_runner._read(session, "get_building_state", ("sim_datetime",)))
    assert len(session.calls) == 2


def test_read_passes_server_error_entry():
    session = StubSession([result({"error": "No simulation state recorded yet."})])
    out = asyncio.run(agent_runner._read(session, "get_building_state", ("sim_datetime",)))
    assert "error" in out and len(session.calls) == 1


def test_call_raises_on_error_result():
    with pytest.raises(ToolCallError):
        asyncio.run(agent_runner._call(StubSession([result(error=True)]), "set_zone_setpoints", {}))


def test_handshake_source_client_and_deadline():
    hs = DecisionHandshake(timeout_s=0.05)
    assert hs.last_source is None
    hs.request_decision({"timestamp": "t"}, fallback=lambda: (18.0, 28.0))
    assert hs.last_source == "deadline_fallback"

    hs = DecisionHandshake(timeout_s=5)
    got = []
    t = threading.Thread(target=lambda: got.append(hs.request_decision({"timestamp": "t"}, lambda: (0, 0))))
    t.start()
    while hs.submit_decision(21.0, 24.0, reasoning="r") is None:
        pass
    t.join()
    assert got == [(21.0, 24.0)]
    assert hs.last_source == "client" and hs.last_reasoning == "r"


def test_native_logs_latency_and_think_chars():
    ok = result({"accepted": True, "applied": {"heating_c": 21, "cooling_c": 24}})
    think = "<think>plan</think>"
    msgs = [{"content": think, "tool_calls": [call("set_zone_setpoints", heating_c=21, cooling_c=24)]}]
    _, stats = run_native(StubSession([ok]), StubOllama(msgs))
    assert stats["think_chars"] == len(think)
    (c,) = stats["call_log"]
    assert c["latency_s"] >= 0 and c["prompt_eval_count"] == 10
