"""Latency benchmark and model check with a fake client; no Ollama."""

import gzip
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "paper"))

import latency_bench  # noqa: E402
import model_check  # noqa: E402

REPLY = json.dumps({"reasoning": "ok", "heating_c": 21, "cooling_c": 24})
INFO = {"host": "h", "gpu": "g", "ollama": "0", "digests": {"a": "d1"}}


class FakeClient:
    def __init__(self, content=REPLY, thinking=None):
        self.content, self.thinking, self.calls = content, thinking, []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "message": {"content": self.content, "thinking": self.thinking},
            "prompt_eval_count": 100, "prompt_eval_duration": 2_000_000_000,
            "eval_count": 20, "eval_duration": 1_000_000_000, "done_reason": "stop",
        }

    def show(self, model):
        return {"template": "{{ .Prompt }}", "capabilities": ["completion"]}


class FakeAgent:
    keep_alive, options, chat_kwargs, system_prompt, think = -1, {"seed": 0}, {"think": False}, "system", False

    def __init__(self, model, client=None):
        self.model, self.client, self.warmed = model, client or FakeClient(), 0

    def warmup(self):
        self.warmed += 1
        return 0.0


def prompt_file(path, name, n):
    with gzip.open(path, "wt") as f:
        for i in range(n):
            f.write(json.dumps({"sim_datetime": f"{name}{i}", "source": "llm",
                                "calls": [{"messages": [{"role": "user", "content": name}]}]}) + "\n")
    return path


def test_prompts_are_shared_between_files(tmp_path):
    a = prompt_file(tmp_path / "a.jsonl.gz", "a", 6)
    b = prompt_file(tmp_path / "b.jsonl.gz", "b", 6)
    got = [p["sim_datetime"] for p in latency_bench.load_prompts([a, b], 4)]
    assert got == ["a0", "a1", "b0", "b1"]


def test_bench_writes_rows_and_percentiles_and_resumes(tmp_path):
    prompts = latency_bench.load_prompts([prompt_file(tmp_path / "p.jsonl.gz", "p", 3)], 3)
    made = []

    def make_agent(model, url):
        made.append(FakeAgent(model))
        return made[-1]

    out = tmp_path / "out"
    latency_bench.run(["a"], prompts, out, "url", make_agent, INFO)
    latency_bench.run(["a", "b"], prompts, out, "url", make_agent, INFO)
    assert [a.model for a in made] == ["a", "b"]
    assert [a.warmed for a in made] == [1, 1]
    call = made[0].client.calls[0]
    assert call["think"] is False and call["format"] and call["options"] == {"seed": 0}
    rows = latency_bench.read_rows(out / "latency_bench.csv")
    assert [r["model"] for r in rows] == ["a"] * 3 + ["b"] * 3
    summary = latency_bench.read_rows(out / "latency_bench_summary.csv")
    assert [s["model"] for s in summary] == ["a", "b"]
    assert summary[0]["calls"] == "3" and summary[0]["parsed"] == "3" and summary[0]["digest"] == "d1"
    assert float(summary[0]["prompt_eval_s_p50"]) == 2.0


def test_bench_refuses_other_prompts(tmp_path):
    prompts = latency_bench.load_prompts([prompt_file(tmp_path / "p.jsonl.gz", "p", 2)], 2)
    latency_bench.run(["a"], prompts, tmp_path, "url", lambda m, u: FakeAgent(m), INFO)
    with pytest.raises(SystemExit):
        latency_bench.run(["b"], prompts[:1], tmp_path, "url", lambda m, u: FakeAgent(m), INFO)


def test_bench_stops_when_a_measured_call_loads_the_model(tmp_path):
    class Cold(FakeClient):
        def chat(self, **kwargs):
            return {**super().chat(**kwargs), "load_duration": 9_000_000_000}

    prompts = latency_bench.load_prompts([prompt_file(tmp_path / "p.jsonl.gz", "p", 2)], 2)
    with pytest.raises(SystemExit):
        latency_bench.run(["a"], prompts, tmp_path, "url", lambda m, u: FakeAgent(m, Cold()), INFO)
    assert not (tmp_path / "latency_bench.csv").exists()


def test_model_check_passes_a_clean_reply():
    record = model_check.check(FakeAgent("a"), "d1")
    assert record["ok"] and record["leaked_replies"] == 0 and record["setpoints"] == (21, 24)


@pytest.mark.parametrize("client", [
    FakeClient("<think>hmm</think>" + REPLY),
    FakeClient(thinking="hmm"),
    FakeClient("not json"),
])
def test_model_check_stops_on_leak_or_bad_reply(client):
    assert not model_check.check(FakeAgent("a", client), "d1")["ok"]


def test_model_check_native_uses_the_runner_prompt_and_server_tools():
    class Caller(FakeClient):
        def chat(self, **kwargs):
            reply = super().chat(**kwargs)
            if "tools" in kwargs:
                reply["message"] = {"content": "", "tool_calls": [{"function": {"name": "get_building_state", "arguments": {}}}]}
            return reply

    client = Caller()
    agent = FakeAgent("a", client)
    agent.options = {"seed": 0, "num_ctx": 8192}
    record = model_check.check(agent, "d1", ["native"])
    assert record["ok"] and record["native_tool_call"] and record["native_first_tool"] == "get_building_state"
    call = client.calls[-1]
    assert "## How you act in this mode" in call["messages"][0]["content"]
    assert {t["function"]["name"] for t in call["tools"]} >= {"get_building_state", "set_zone_setpoints"}
