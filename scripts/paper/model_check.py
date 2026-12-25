"""Check each model before it is used: digest, chat template and leaked reasoning.

One structured decision per model (and, with --modes, the first completion of a
native tool-calling decision), built with the same prompts and settings the
sweep uses. Exits 1 if a structured reply does not
parse to finite setpoints or any reply carries reasoning text.

Usage: PYTHONPATH=src python scripts/paper/model_check.py --host http://127.0.0.1:11434 MODEL [MODEL ...]
"""

import argparse
import asyncio
import json
import math
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from abms.agent_runner import (  # noqa: E402
    NativeToolCallError, _mcp_tool_to_ollama, build_llm_agent, build_native_system_prompt, run_native_decision,
)
from abms.controllers.llm_agent import REPLY_SCHEMA, build_user_prompt, new_stats, strip_think  # noqa: E402
from abms.datastore import SharedState  # noqa: E402
from abms.decision_handshake import DecisionHandshake  # noqa: E402
from abms.decision_parsing import DecisionParseError, parse_decision  # noqa: E402
from abms.mcp_server import build_server  # noqa: E402

STATE = {
    "sim_datetime": "1991-01-14T09:00:00",
    "outdoor_temp_c": -2.0,
    "occupied": True,
    "zones": {"SPACE1-1": {"temp_c": 20.4, "occupants": 3}},
    "current_setpoints": {"heating_c": 20.0, "cooling_c": 25.0},
}
GOALS = {"goals": "keep occupied zones comfortable and use little energy"}


def leaked_chars(message) -> int:
    """Reasoning text in a reply: think blocks in the content plus the thinking field."""
    return strip_think(message.get("content") or "")[1] + len(message.get("thinking") or "")


def template_info(shown) -> dict:
    template = shown.get("template") or ""
    return {
        "template_chars": len(template),
        "template_has_think_switch": ".Think" in template or ".IsThinkSet" in template,
        "capabilities": list(shown.get("capabilities") or []),
    }


def native_reply(agent):
    """The first completion of a native-mode decision, sent by the runner's own
    code with the server's tools, and the tool names. No tool is run."""
    server = build_server(SharedState(), DecisionHandshake(), 60)
    tools = [_mcp_tool_to_ollama(t) for t in asyncio.run(server.list_tools())]
    replies = []

    class Recorder:
        def chat(self, **kwargs):
            replies.append(agent.client.chat(keep_alive=agent.keep_alive, **kwargs))
            return replies[-1]

    try:
        asyncio.run(run_native_decision(
            None, tools, Recorder(), agent.model, agent.options, build_native_system_prompt(agent.system_prompt),
            new_stats(), max_rounds=1, chat_kwargs=agent.chat_kwargs,
        ))
    except NativeToolCallError:
        if not replies:  # the request itself failed
            raise
    return replies[0], {t["function"]["name"] for t in tools}


def check(agent, digest, modes=("structured",)) -> dict:
    """The check record of one model. record["ok"] is False on a reason to stop."""
    record = {"model": agent.model, "digest": digest, "think_sent": agent.think, "ok": True, "leaked_replies": 0, "leaked_chars": 0}
    record.update(template_info(agent.client.show(agent.model)))
    for mode in modes:
        if mode == "structured":
            response = agent.client.chat(
                model=agent.model,
                messages=[{"role": "system", "content": agent.system_prompt},
                          {"role": "user", "content": build_user_prompt(STATE, GOALS, {"decisions": []})}],
                format=REPLY_SCHEMA, keep_alive=agent.keep_alive, options=agent.options, **agent.chat_kwargs,
            )
        else:
            response, tool_names = native_reply(agent)
        message = response["message"]
        chars = leaked_chars(message)
        record["leaked_replies"] += int(chars > 0)
        record["leaked_chars"] += chars
        record["ok"] = record["ok"] and chars == 0
        if mode == "structured":
            try:
                decision = parse_decision(strip_think(message.get("content") or "")[0])
                setpoints = (decision.heating_c, decision.cooling_c)
            except DecisionParseError as e:
                setpoints = None
                record["parse_error"] = str(e)
            record["setpoints"] = setpoints
            record["ok"] = record["ok"] and setpoints is not None and all(math.isfinite(x) for x in setpoints)
        else:
            calls = message.get("tool_calls") or []
            record["native_first_tool"] = calls[0]["function"]["name"] if calls else None
            record["native_tool_call"] = record["native_first_tool"] in tool_names
    return record


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("models", nargs="+")
    p.add_argument("--host", default="http://127.0.0.1:11434")
    p.add_argument("--modes", default="structured,native")
    p.add_argument("--out", help="write the records as JSON")
    args = p.parse_args(argv)
    records = []
    for model in args.models:
        # A cold load of a large model can outlast the sweep's request timeout.
        agent = build_llm_agent({"model": model, "host": args.host, "seed": 0, "request_timeout_s": 900})[0]
        digests = {m.model: m.digest for m in agent.client.list().models}
        agent.warmup()
        record = check(agent, digests.get(model) or digests.get(f"{model}:latest"), args.modes.split(","))
        print(json.dumps(record), flush=True)
        records.append(record)
    if args.out:
        Path(args.out).write_text(json.dumps(records, indent=2) + "\n")
    bad = [r["model"] for r in records if not r["ok"]]
    if bad:
        print(f"check failed for: {', '.join(bad)}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
