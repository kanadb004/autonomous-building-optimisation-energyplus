"""Prompt building, the Ollama call, and the repair retry.

This module takes state the caller already gathered and returns one parsed
decision. It doesn't touch MCP or asyncio, which keeps it testable without
a live simulation or a live model; that loop lives in agent_runner.

Every call is a fresh conversation. Recent history is passed in as data,
never as accumulated chat turns.
"""

import json
import re
import time
from pathlib import Path

import httpx
import ollama

from abms.controllers.rulebased import RuleBasedController
from abms.encodings import encode
from abms.decision_parsing import Decision, DecisionParseError, parse_decision

REPO_ROOT = Path(__file__).resolve().parents[3]
SYSTEM_PROMPT_PATH = REPO_ROOT / "prompts" / "controller_system.md"


# Cap on tokens per completion, for every model: about twice the longest
# normal reply, so a model that runs away costs seconds, not minutes.
NUM_PREDICT = 400

# Sent as Ollama's `format` in structured mode, so decoding is constrained to
# the reply's keys (plain "json" let some models echo the input payload).
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "heating_c": {"type": "number"},
        "cooling_c": {"type": "number"},
    },
    "required": ["reasoning", "heating_c", "cooling_c"],
}

USAGE_KEYS = ("prompt_eval_count", "eval_count", "total_duration", "load_duration")
# A prompt this close to num_ctx may have been truncated by Ollama.
CTX_MARGIN = 16


_THINK_BLOCK = re.compile(r"<think>.*?(?:</think>|$)", re.S | re.I)


def strip_think(text: str) -> tuple:
    """Remove <think>...</think> blocks (an unclosed one runs to the end).
    Returns (clean_text, characters inside the removed blocks); whitespace
    trimmed around the text is not thinking."""
    text = text or ""
    removed = sum(len(m.group(0)) for m in _THINK_BLOCK.finditer(text))
    return _THINK_BLOCK.sub("", text).strip(), removed


class OllamaUnavailableError(RuntimeError):
    """Ollama could not be reached. Fall back rather than retry; a downed
    server won't recover mid-retry."""


def load_system_prompt() -> str:
    return SYSTEM_PROMPT_PATH.read_text()


def new_stats() -> dict:
    """Per-decision call record: counts, summed usage and the exact prompts."""
    return {
        "llm_calls": 0,
        "repair_used": False,
        "parse_error": None,
        "usage": dict.fromkeys(USAGE_KEYS, 0),
        "ctx_overflow": False,
        "think_chars": 0,
        "truncated": False,
        "calls": [],
        "call_log": [],
    }


def usage_of(response) -> dict:
    """The token and timing counters of one Ollama reply; missing ones are 0."""
    return {k: (response.get(k) or 0) for k in USAGE_KEYS}


def _plain(obj):
    """JSON-safe copy; the ollama client returns pydantic objects."""
    return json.loads(json.dumps(obj, default=lambda o: o.model_dump() if hasattr(o, "model_dump") else str(o)))


def record_call(stats: dict, messages: list, reply, response, num_ctx: int, latency_s: float = 0.0) -> dict:
    """Add one completion to stats and return its usage. latency_s is the
    wall time of the one Ollama request; durations are ns, as Ollama reports."""
    usage = usage_of(response)
    stats["llm_calls"] += 1
    stats["call_log"].append(
        {
            "latency_s": round(latency_s, 3),
            "prompt_eval_count": usage["prompt_eval_count"],
            "prompt_eval_duration": response.get("prompt_eval_duration") or 0,
            "eval_count": usage["eval_count"],
            "eval_duration": response.get("eval_duration") or 0,
            "done_reason": response.get("done_reason"),
        }
    )
    if response.get("done_reason") == "length":
        stats["truncated"] = True
    for k, v in usage.items():
        stats["usage"][k] += v
    if usage["prompt_eval_count"] >= num_ctx - CTX_MARGIN:
        stats["ctx_overflow"] = True
    stats["calls"].append({"messages": _plain(messages), "reply": _plain(reply), "usage": usage})
    return usage


def merge_stats(into: dict, other: dict) -> None:
    """Fold another call record (e.g. the structured retry after a native
    failure) into a decision-level one."""
    into["llm_calls"] += other["llm_calls"]
    for k, v in other["usage"].items():
        into["usage"][k] += v
    into["ctx_overflow"] = into["ctx_overflow"] or other["ctx_overflow"]
    into["calls"].extend(other["calls"])
    into["call_log"].extend(other["call_log"])
    into["think_chars"] += other["think_chars"]
    into["truncated"] = into["truncated"] or other["truncated"]
    into["repair_used"] = into["repair_used"] or other["repair_used"]
    into["parse_error"] = into["parse_error"] or other["parse_error"]


def render_feedback_block(previous_feedback: dict | None) -> str:
    """Tell the model what the guardrails did to its last decision, so it
    can adapt. Empty on the first decision of a session."""
    if previous_feedback is None:
        return ""
    requested = previous_feedback.get("requested")
    applied = previous_feedback.get("applied") or {}
    notes = previous_feedback.get("guardrail_notes") or []
    if requested and (
        requested.get("heating_c") != applied.get("heating_c")
        or requested.get("cooling_c") != applied.get("cooling_c")
        or notes
    ):
        return (
            "Your previous decision was adjusted by the safety layer; account for this.\n"
            f"You requested: heating={requested.get('heating_c')} cooling={requested.get('cooling_c')}\n"
            f"What was applied: heating={applied.get('heating_c')} cooling={applied.get('cooling_c')}\n"
            f"Why: {'; '.join(notes) if notes else 'guardrail adjustment'}\n"
        )
    return (
        f"Your previous decision (heating={applied.get('heating_c')} "
        f"cooling={applied.get('cooling_c')}) was applied unmodified; no adjustment was needed.\n"
    )


def build_user_prompt(
    state: dict,
    goals: dict,
    history: dict,
    previous_feedback: dict | None = None,
    encoding: str = "json_pretty",
    precision: int | None = None,
) -> str:
    """Pack the three read-tool responses into one data block for the
    model, after the guardrail feedback block."""
    payload = {
        "current_state": state,
        "goals_and_constraints": goals,
        "recent_history": history,
    }
    feedback_block = render_feedback_block(previous_feedback)
    return (
        f"{feedback_block}"
        "Decide the next heating and cooling setpoints (deg C) for this "
        "building, given the following data.\n\n"
        f"{encode(payload, encoding, precision)}\n\n"
        'Respond with ONLY a JSON object: {"reasoning": "<1-2 sentence '
        'explanation>", "heating_c": <number>, "cooling_c": <number>}.'
    )


REPAIR_PROMPT_TEMPLATE = (
    "Your previous reply could not be parsed: {error}\n"
    'Reply again with ONLY a single JSON object of the exact form '
    '{{"reasoning": "<1-2 sentence explanation>", "heating_c": <number>, '
    '"cooling_c": <number>}}. No other text, no markdown fences.'
)


class LLMAgent:
    """Everything model-specific is the model string and the host, both
    settable from config or env."""

    def __init__(
        self,
        model: str,
        host: str,
        temperature: float = 0.2,
        keep_alive: str | int = -1,
        request_timeout_s: float = 30.0,
        max_repair_retries: int = 1,
        seed: int | None = None,
        num_ctx: int = 8192,
        think: bool | None = None,
        sampling: dict | None = None,
        num_predict: int = NUM_PREDICT,
        encoding: str = "json_pretty",
        precision: int | None = None,
    ):
        self.model = model
        self.temperature = temperature
        self.keep_alive = keep_alive
        self.max_repair_retries = max_repair_retries
        self.seed = seed
        self.num_ctx = num_ctx
        self.think = think
        self.sampling = dict(sampling or {})
        self.num_predict = num_predict
        self.encoding = encoding
        self.precision = precision
        self.last_usage: dict | None = None
        self.last_stats: dict = new_stats()
        self.unloaded: dict = {"models": [], "failed": []}
        self._client = ollama.Client(host=host, timeout=request_timeout_s)
        self._system_prompt = load_system_prompt()

    @property
    def client(self) -> ollama.Client:
        """Exposed so native tool-calling mode can reuse this client
        instead of building a second one."""
        return self._client

    @property
    def system_prompt(self) -> str:
        return self._system_prompt

    @property
    def options(self) -> dict:
        """The Ollama options sent with every call."""
        opts = {"temperature": self.temperature, "num_ctx": self.num_ctx, "num_predict": self.num_predict}
        opts.update(self.sampling)
        if self.seed is not None:
            opts["seed"] = self.seed
        return opts

    @property
    def chat_kwargs(self) -> dict:
        """Extra chat() arguments shared by structured and native calls."""
        return {} if self.think is None else {"think": self.think}

    def propose(
        self, state: dict, goals: dict, history: dict, previous_feedback: dict | None = None
    ) -> Decision:
        """Return a validated Decision.

        Raises OllamaUnavailableError if the model can't be reached, or
        DecisionParseError if every reply was malformed. Callers fall back
        on either, though they may want to log them differently.

        previous_feedback is the last cycle's write result, or None on the
        first decision.
        """
        messages = [
            {"role": "system", "content": self._system_prompt},
            {
                "role": "user",
                "content": build_user_prompt(
                    state, goals, history, previous_feedback, self.encoding, self.precision
                ),
            },
        ]
        last_error = None
        self.last_stats = stats = new_stats()
        for attempt in range(self.max_repair_retries + 1):
            raw = self._complete(messages, stats)
            try:
                return parse_decision(raw)
            except DecisionParseError as e:
                last_error = e
                stats["parse_error"] = stats["parse_error"] or str(e)
                stats["repair_used"] = attempt < self.max_repair_retries
                messages.append({"role": "assistant", "content": raw})
                messages.append({"role": "user", "content": REPAIR_PROMPT_TEMPLATE.format(error=e)})
        raise last_error

    def unload(self) -> dict:
        """Unload every model Ollama has resident (plus this one), so no earlier
        model holds memory and the prompt cache starts empty. A failure is not
        fatal; the result lists what was unloaded and what failed."""
        names = []
        try:
            names = [m.get("model") or m.get("name") if isinstance(m, dict) else (m.model or m.name)
                     for m in self._client.ps()["models"]]
        except Exception as e:
            print(f"[llm_agent] could not list resident models: {e}", flush=True)
        done, failed = [], []
        for name in dict.fromkeys([*names, self.model]):
            try:
                self._client.generate(model=name, keep_alive=0)
                done.append(name)
            except Exception as e:
                failed.append(name)
                print(f"[llm_agent] unload of {name} failed: {e}", flush=True)
        self.unloaded = {"models": done, "failed": failed}
        return self.unloaded

    def warmup(self) -> float:
        """Unload, then one throwaway completion so the model is loaded (and
        kept loaded) before the first decision, with no cache carried over from
        an earlier run. Returns the wall time; a failure is not fatal, the
        decisions fall back as usual."""
        self.unload()
        started = time.monotonic()
        try:
            self._client.chat(
                model=self.model,
                messages=[
                    {"role": "system", "content": self._system_prompt},
                    {"role": "user", "content": "Reply with an empty JSON object."},
                ],
                format=REPLY_SCHEMA,
                keep_alive=self.keep_alive,
                options={**self.options, "num_predict": 8},
                **self.chat_kwargs,
            )
        except Exception as e:
            print(f"[llm_agent] warm-up call failed: {e}", flush=True)
        return round(time.monotonic() - started, 3)

    def _complete(self, messages: list, stats: dict | None = None) -> str:
        started = time.monotonic()
        try:
            response = self._client.chat(
                model=self.model,
                messages=messages,
                format=REPLY_SCHEMA,
                keep_alive=self.keep_alive,
                options=self.options,
                **self.chat_kwargs,
            )
        except ConnectionError as e:
            # ollama-py raises the builtin ConnectionError when the host is
            # unreachable. A bad model name raises something else and is
            # deliberately not caught here; that's a config bug.
            raise OllamaUnavailableError(f"could not reach Ollama: {e}") from e
        except httpx.TransportError as e:
            # Timeouts aren't rewrapped into ConnectionError, so catch them
            # separately. A slow Ollama should fail like a refused one
            # rather than kill the run.
            raise OllamaUnavailableError(f"Ollama request failed: {e}") from e
        raw = response["message"]["content"]
        content, think_chars = strip_think(raw)
        if stats is not None:
            stats["think_chars"] += think_chars
            self.last_usage = record_call(
                stats, messages, raw, response, self.num_ctx, time.monotonic() - started
            )
        return content


class FakeLLMAgent:
    """Stands in for LLMAgent on CPU-only runs: answers with the rule-based
    decision and reports fixed usage."""

    model = "fake"
    temperature = 0.0
    num_ctx = 8192
    system_prompt = ""

    unloaded = {"models": [], "failed": []}

    def unload(self) -> dict:
        return self.unloaded

    def warmup(self) -> float:
        return 0.0

    def __init__(self, encoding: str = "json_pretty", precision: int | None = None):
        self.encoding = encoding
        self.precision = precision
        self.last_stats = new_stats()
        self._rules = RuleBasedController()

    def propose(self, state, goals, history, previous_feedback=None) -> Decision:
        heating_c, cooling_c = self._rules.decide(state)
        prompt = build_user_prompt(state, goals, history, previous_feedback, self.encoding, self.precision)
        messages = [{"role": "user", "content": prompt}]
        reply = {"reasoning": "fake agent", "heating_c": heating_c, "cooling_c": cooling_c}
        fake = {"prompt_eval_count": 100, "eval_count": 20, "total_duration": 0, "load_duration": 0}
        self.last_stats = new_stats()
        record_call(self.last_stats, messages, json.dumps(reply), fake, self.num_ctx)
        return Decision(heating_c=heating_c, cooling_c=cooling_c, reasoning="fake agent")
