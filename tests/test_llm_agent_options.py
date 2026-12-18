import json

from abms.controllers.llm_agent import FakeLLMAgent, LLMAgent

GOOD = json.dumps({"reasoning": "ok", "heating_c": 21.0, "cooling_c": 24.0})
STATE = {"occupied": True, "zones": {}}


class StubClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.events = []
        self.prompt_eval_count = 100

    resident = ()

    def ps(self):
        return {"models": [{"model": m} for m in self.resident]}

    def generate(self, **kwargs):
        self.events.append(("unload", kwargs))

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        self.events.append(("chat", kwargs))
        return {
            "message": {"content": self.replies.pop(0)},
            "prompt_eval_count": self.prompt_eval_count,
            "eval_count": 10,
            "total_duration": 5,
            "load_duration": 1,
        }


def make_agent(replies, **kwargs):
    agent = LLMAgent(model="m", host="http://localhost:1", **kwargs)
    agent._client = StubClient(replies)
    return agent


def test_options_pass_through():
    agent = make_agent([GOOD], temperature=0.1, seed=7, num_ctx=4096)
    agent.propose(STATE, {}, {})
    call = agent._client.calls[0]
    assert call["options"] == {"temperature": 0.1, "num_ctx": 4096, "num_predict": 400, "seed": 7}
    assert "think" not in call


def test_seed_omitted_and_think_passed_when_set():
    agent = make_agent([GOOD], think=False)
    agent.propose(STATE, {}, {})
    call = agent._client.calls[0]
    assert "seed" not in call["options"]
    assert call["options"]["num_ctx"] == 8192
    assert call["think"] is False


def test_usage_and_prompts_recorded():
    agent = make_agent(["not json", GOOD])
    agent.propose(STATE, {}, {})
    stats = agent.last_stats
    assert stats["llm_calls"] == 2
    assert stats["repair_used"] is True
    assert stats["parse_error"]
    assert stats["usage"]["prompt_eval_count"] == 200
    assert stats["usage"]["eval_count"] == 20
    assert agent.last_usage["prompt_eval_count"] == 100
    assert stats["calls"][0]["messages"][0]["role"] == "system"
    assert len(stats["calls"][1]["messages"]) == 4


def test_clean_reply_needs_no_repair():
    agent = make_agent([GOOD])
    agent.propose(STATE, {}, {})
    assert agent.last_stats["repair_used"] is False
    assert agent.last_stats["parse_error"] is None


def test_ctx_overflow_flag():
    agent = make_agent([GOOD], num_ctx=1000)
    agent._client.prompt_eval_count = 990
    agent.propose(STATE, {}, {})
    assert agent.last_stats["ctx_overflow"] is True
    agent = make_agent([GOOD], num_ctx=1000)
    agent._client.prompt_eval_count = 900
    agent.propose(STATE, {}, {})
    assert agent.last_stats["ctx_overflow"] is False


def test_fake_agent_returns_rulebased_decision():
    fake = FakeLLMAgent()
    decision = fake.propose({"occupied": True}, {}, {})
    assert (decision.heating_c, decision.cooling_c) == (21.0, 24.0)
    assert fake.last_stats["llm_calls"] == 1
    assert fake.last_stats["usage"]["prompt_eval_count"] > 0


def test_think_blocks_stripped_before_parsing_and_counted():
    reply = f"<think>let me reason about it</think>\n{GOOD}"
    agent = make_agent([reply])
    decision = agent.propose(STATE, {}, {})
    assert decision.heating_c == 21.0
    assert agent.last_stats["think_chars"] == len("<think>let me reason about it</think>")
    assert agent.last_stats["repair_used"] is False


def test_unclosed_think_block_is_removed():
    from abms.controllers.llm_agent import strip_think

    assert strip_think("<think>never ends")[0] == ""
    assert strip_think(GOOD) == (GOOD, 0)


def test_call_log_has_latency_and_durations():
    agent = make_agent([GOOD])
    agent.propose(STATE, {}, {})
    (c,) = agent.last_stats["call_log"]
    assert set(c) == {"latency_s", "prompt_eval_count", "prompt_eval_duration", "eval_count", "eval_duration", "done_reason"}
    assert c["prompt_eval_count"] == 100 and c["latency_s"] >= 0


def test_warmup_is_one_throwaway_call_with_keep_alive_forever():
    agent = make_agent([GOOD])
    assert agent.warmup() >= 0
    (call,) = agent._client.calls
    assert call["keep_alive"] == -1
    assert call["options"]["num_ctx"] == agent.num_ctx and call["options"]["num_predict"] == 8
    assert agent.last_stats["llm_calls"] == 0  # not counted as a decision call


def test_warmup_unloads_first_then_the_first_decision_follows():
    agent = make_agent([GOOD, GOOD])
    agent.warmup()
    agent.propose(STATE, {}, {})
    kinds = [kind for kind, _ in agent._client.events]
    assert kinds == ["unload", "chat", "chat"]
    unload = agent._client.events[0][1]
    assert unload["keep_alive"] == 0 and unload["model"] == "m"
    assert agent._client.events[1][1]["options"]["num_predict"] == 8  # the warm-up call
    assert agent._client.events[2][1]["options"]["num_predict"] != 8  # a decision


def test_unload_failure_is_not_fatal():
    agent = make_agent([GOOD])
    agent._client.generate = lambda **kw: (_ for _ in ()).throw(ConnectionError("down"))
    assert agent.warmup() >= 0
    assert len(agent._client.calls) == 1


def test_warmup_failure_is_not_fatal():
    agent = make_agent([])
    agent._client.chat = lambda **kw: (_ for _ in ()).throw(ConnectionError("down"))
    assert agent.warmup() >= 0
    assert FakeLLMAgent().warmup() == 0.0


def test_structured_calls_send_the_reply_schema_as_format():
    from abms.controllers.llm_agent import REPLY_SCHEMA

    agent = make_agent([GOOD, GOOD])
    agent.propose(STATE, {}, {})
    agent.warmup()
    assert [c["format"] for c in agent._client.calls] == [REPLY_SCHEMA, REPLY_SCHEMA]
    assert set(REPLY_SCHEMA["required"]) == {"reasoning", "heating_c", "cooling_c"}


def test_sampling_overrides_and_cap_reach_ollama():
    agent = make_agent([GOOD], sampling={"temperature": 0.7, "top_p": 0.8, "top_k": 20}, seed=3)
    agent.propose(STATE, {}, {})
    opts = agent._client.calls[0]["options"]
    assert (opts["temperature"], opts["top_p"], opts["top_k"], opts["seed"], opts["num_predict"]) == (0.7, 0.8, 20, 3, 400)


def test_qwen3_gets_vendor_sampling_and_others_do_not(monkeypatch):
    from abms import agent_runner

    q3, _, _ = agent_runner.build_llm_agent({"model": "qwen3:4b-q4_K_M"})
    assert q3.think is False and q3.sampling == {"temperature": 0.7, "top_p": 0.8, "top_k": 20}
    q25, _, _ = agent_runner.build_llm_agent({"model": "qwen2.5:3b-instruct"})
    assert q25.sampling == {} and q25.options["temperature"] == 0.2


def test_length_cut_is_flagged_truncated_and_repaired():
    agent = make_agent(['{"reasoning": "cut', GOOD])
    agent._client.done = ["length", "stop"]
    orig = agent._client.chat

    def chat(**kw):
        r = orig(**kw)
        r["done_reason"] = agent._client.done.pop(0)
        return r

    agent._client.chat = chat
    agent.propose(STATE, {}, {})
    assert agent.last_stats["truncated"] is True and agent.last_stats["repair_used"] is True
    assert [c["done_reason"] for c in agent.last_stats["call_log"]] == ["length", "stop"]


def cli_args(**kw):
    import types

    base = dict(seed=0, request_timeout_s=None, no_fallback=False, encoding="json_pretty", precision=None, num_ctx=None)
    return types.SimpleNamespace(**{**base, **kw})


def test_cli_seed_reaches_every_call():
    from abms.agent_runner import build_llm_agent, llm_overrides

    args = cli_args(seed=5)
    agent, _, _ = build_llm_agent(llm_overrides(args))
    assert agent.seed == 5
    agent._client = StubClient([GOOD])
    agent.propose(STATE, {}, {})
    assert agent._client.calls[0]["options"]["seed"] == 5
    agent._client = StubClient([GOOD])
    agent.warmup()
    assert agent._client.calls[0]["options"]["seed"] == 5


def test_no_repair_goes_straight_to_failure():
    import pytest

    from abms.decision_parsing import DecisionParseError

    agent = make_agent(["not json", GOOD], max_repair_retries=0)
    with pytest.raises(DecisionParseError):
        agent.propose(STATE, {}, {})
    assert agent.last_stats["llm_calls"] == 1
    assert agent.last_stats["repair_used"] is False


def test_no_fallback_flag_sets_zero_retries():
    from abms.agent_runner import build_llm_agent, llm_overrides

    args = cli_args(no_fallback=True)
    agent, _, _ = build_llm_agent(llm_overrides(args))
    assert agent.max_repair_retries == 0


def test_encoding_options_reach_the_prompt():
    agent = make_agent([GOOD], encoding="json_compact", precision=1)
    agent.propose({"occupied": True, "t": 21.456}, {}, {})
    prompt = agent._client.calls[0]["messages"][1]["content"]
    assert '"t":21.5' in prompt


def test_cli_encoding_and_num_ctx():
    from abms.agent_runner import build_llm_agent, llm_overrides

    agent, _, _ = build_llm_agent(llm_overrides(cli_args(encoding="toon", precision=1, num_ctx=16384)))
    assert (agent.encoding, agent.precision, agent.num_ctx) == ("toon", 1, 16384)


def test_every_resident_model_is_unloaded_before_warmup_and_the_first_decision():
    agent = make_agent([GOOD, GOOD])
    agent._client.resident = ("other:7b", "m")
    agent.warmup()
    agent.propose(STATE, {}, {})
    kinds = [kind for kind, _ in agent._client.events]
    assert kinds == ["unload", "unload", "chat", "chat"]
    assert [e[1]["model"] for e in agent._client.events[:2]] == ["other:7b", "m"]
    assert all(e[1]["keep_alive"] == 0 for e in agent._client.events[:2])
    assert agent.unloaded == {"models": ["other:7b", "m"], "failed": []}


def test_unload_failure_of_one_model_is_recorded_and_not_fatal():
    agent = make_agent([GOOD])
    agent._client.resident = ("other:7b",)

    def generate(**kw):
        if kw["model"] == "other:7b":
            raise ConnectionError("busy")
        agent._client.events.append(("unload", kw))

    agent._client.generate = generate
    assert agent.warmup() >= 0
    assert agent.unloaded == {"models": ["m"], "failed": ["other:7b"]}
    assert len(agent._client.calls) == 1  # the warm-up still ran


def test_unload_when_the_resident_list_is_unavailable_still_unloads_own_model():
    agent = make_agent([GOOD])
    agent._client.ps = lambda: (_ for _ in ()).throw(ConnectionError("down"))
    agent.warmup()
    assert agent.unloaded == {"models": ["m"], "failed": []}


def test_whitespace_is_not_counted_as_thinking():
    from abms.controllers.llm_agent import strip_think

    assert strip_think(f"\n  {GOOD}\n\n") == (GOOD, 0)
    assert strip_think("<think>ab</think>\n\nx\n") == ("x", len("<think>ab</think>"))
    assert strip_think("<think>never ends") == ("", len("<think>never ends"))
