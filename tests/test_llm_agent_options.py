import json

from abms.controllers.llm_agent import FakeLLMAgent, LLMAgent

GOOD = json.dumps({"reasoning": "ok", "heating_c": 21.0, "cooling_c": 24.0})
STATE = {"occupied": True, "zones": {}}


class StubClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.prompt_eval_count = 100

    def chat(self, **kwargs):
        self.calls.append(kwargs)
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
    assert call["options"] == {"temperature": 0.1, "num_ctx": 4096, "seed": 7}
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
    assert agent.last_stats["think_chars"] == len(reply) - len(GOOD)
    assert agent.last_stats["repair_used"] is False


def test_unclosed_think_block_is_removed():
    from abms.controllers.llm_agent import strip_think

    assert strip_think("<think>never ends")[0] == ""
    assert strip_think(GOOD) == (GOOD, 0)


def test_call_log_has_latency_and_durations():
    agent = make_agent([GOOD])
    agent.propose(STATE, {}, {})
    (c,) = agent.last_stats["call_log"]
    assert set(c) == {"latency_s", "prompt_eval_count", "prompt_eval_duration", "eval_duration"}
    assert c["prompt_eval_count"] == 100 and c["latency_s"] >= 0


def test_warmup_is_one_throwaway_call_with_keep_alive_forever():
    agent = make_agent([GOOD])
    assert agent.warmup() >= 0
    (call,) = agent._client.calls
    assert call["keep_alive"] == -1
    assert call["options"]["num_ctx"] == agent.num_ctx and call["options"]["num_predict"] == 8
    assert agent.last_stats["llm_calls"] == 0  # not counted as a decision call


def test_warmup_failure_is_not_fatal():
    agent = make_agent([])
    agent._client.chat = lambda **kw: (_ for _ in ()).throw(ConnectionError("down"))
    assert agent.warmup() >= 0
    assert FakeLLMAgent().warmup() == 0.0
