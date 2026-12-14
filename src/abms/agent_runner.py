"""MCP client side of the loop.

Spawns abms.mcp_server as a stdio subprocess. At each decision point it
reads state, asks the LLM for setpoints, and submits them.

If Ollama is down or its output won't parse, the runner computes the
rule-based decision itself and submits that, so a decision never waits out
the server's handshake timeout. That timeout is still there as a backstop
in case this process dies.
"""

import argparse
import asyncio
import gzip
import json
import math
import os
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from abms import config, metrics
from abms.controllers.llm_agent import (
    FakeLLMAgent,
    LLMAgent,
    OllamaUnavailableError,
    merge_stats,
    new_stats,
    record_call,
    strip_think,
)
from abms.controllers.rulebased import HoldLastController, RuleBasedController
from abms.decision_parsing import DecisionParseError
from abms.encodings import ENCODINGS

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IDF = REPO_ROOT / "models" / "building.idf"
DEFAULT_EPW = REPO_ROOT / "models" / "weather" / "USA_IL_Chicago-OHare.Intl.AP.725300_TMY3.epw"

POLL_INTERVAL_S = 0.5
# No sim-time movement for this long means the run has ended, or hung.
STALL_TIMEOUT_S = 120.0

# Cap on tool-calling rounds per decision, so a model that never calls
# set_zone_setpoints can't hang the loop.
NATIVE_MAX_ROUNDS = 6
# Structured handshake deadline for the Mac platform; see llm_agent.request_timeout_s.
STRUCTURED_TIMEOUT_S = 120.0
# Native decisions take 2-4 completions, which can outlast the usual
# handshake timeout, so native sessions start the server with a bigger one.
NATIVE_TIMEOUT_S = 180.0


class NativeToolCallError(RuntimeError):
    """Native tool-calling failed. Callers fall back to structured mode.

    kind is one of no_tool_call, unknown_tool, invalid_args, rejected,
    tool_error, round_cap, chat_error.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class ToolCallError(RuntimeError):
    """The MCP server answered a tool call with an error result, e.g. an
    argument that failed schema validation."""


class ReadFailure(RuntimeError):
    """A read tool result was unusable twice in a row."""


# Keys a read result must carry before the runner relies on it.
STATE_KEYS = ("sim_datetime", "awaiting_decision", "zones", "occupied", "current_setpoints")
GOALS_KEYS = ("goals", "guardrail_bounds_c")
HISTORY_KEYS = ("hourly",)
RAW_HISTORY_KEYS = ("rows",)


def _mcp_tool_to_ollama(tool) -> dict:
    """Convert an MCP tool into Ollama's function-calling format."""
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.inputSchema or {"type": "object", "properties": {}},
        },
    }


def build_native_system_prompt(structured_prompt: str) -> str:
    """Reuse the structured system prompt, swapping the JSON-output section
    for tool-calling instructions. The prompt file itself is untouched."""
    goals_section = structured_prompt.split("## Required output format")[0]
    return (
        goals_section
        + "## How you act in this mode\n\n"
        "You have tools available to read building state, goals/constraints, "
        "and recent history, and to submit your decision. Call read-tools as "
        "needed, then call `set_zone_setpoints` exactly once to submit your "
        "heating_c/cooling_c decision with a short `reasoning` string. You "
        "are not finished until you have called `set_zone_setpoints`.\n"
    )


async def run_native_decision(
    session: ClientSession,
    tools_spec: list,
    ollama_client,
    model: str,
    options: dict,
    system_prompt: str,
    stats: dict,
    max_rounds: int = NATIVE_MAX_ROUNDS,
    chat_kwargs: dict | None = None,
) -> dict:
    """One decision with the model driving its own tool calls.

    Returns heating_c, cooling_c, reasoning and the write result once
    set_zone_setpoints has been accepted. Every completion is added to
    stats, including those of a decision that ends in an error.
    """
    tool_names = {t["function"]["name"] for t in tools_spec}
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": (
                "Decide the next heating and cooling setpoints for this "
                "building. Use the tools to gather state before deciding, "
                "then call set_zone_setpoints exactly once to finish."
            ),
        },
    ]

    for _ in range(max_rounds):
        call_started = time.monotonic()
        try:
            response = ollama_client.chat(
                model=model,
                messages=messages,
                tools=tools_spec,
                options=options,
                **(chat_kwargs or {}),
            )
        except Exception as e:
            raise NativeToolCallError("chat_error", f"native chat call failed: {e}") from e

        message = response["message"]
        record_call(stats, messages, message, response, options["num_ctx"], time.monotonic() - call_started)
        stats["think_chars"] += strip_think(message.get("content") or "")[1]
        tool_calls = message.get("tool_calls") or []
        if not tool_calls:
            raise NativeToolCallError("no_tool_call", "model returned no tool call")
        messages.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": tool_calls})

        for call in tool_calls:
            name = call["function"]["name"]
            arguments = call["function"]["arguments"] or {}
            if name not in tool_names:
                raise NativeToolCallError("unknown_tool", f"model called unknown tool {name!r}")
            if name == "set_zone_setpoints" and not (
                isinstance(arguments.get("heating_c"), (int, float)) and isinstance(arguments.get("cooling_c"), (int, float))
            ):
                raise NativeToolCallError("invalid_args", f"set_zone_setpoints called with invalid arguments {arguments!r}")
            try:
                result = await _call(session, name, arguments)
            except Exception as e:
                raise NativeToolCallError("tool_error", f"tool call {name!r} failed: {e}") from e
            messages.append({"role": "tool", "content": json.dumps(result)})

            if name == "set_zone_setpoints":
                if not result.get("accepted"):
                    raise NativeToolCallError("rejected", f"set_zone_setpoints rejected: {result.get('reason')}")
                applied = result.get("applied") or {}
                return {
                    "heating_c": applied.get("heating_c"),
                    "cooling_c": applied.get("cooling_c"),
                    "reasoning": arguments.get("reasoning", ""),
                    "write_result": result,
                }

    raise NativeToolCallError("round_cap", f"round cap ({max_rounds}) reached without set_zone_setpoints")


FAULT_FLAGS = {
    "latency_s": "--fault-latency-s",
    "timeout_p": "--fault-timeout-p",
    "malformed_p": "--fault-malformed-p",
    "stale_p": "--fault-stale-p",
    "seed": "--fault-seed",
}


def fault_args(faults: dict | None) -> list:
    return [x for key, flag in FAULT_FLAGS.items() if (faults or {}).get(key) is not None for x in (flag, str(faults[key]))]


def expected_decision_count(period_days: float, decision_interval_minutes: int) -> int:
    return math.ceil(period_days * 24 * 60 / decision_interval_minutes)


def _log(line: str) -> None:
    print(line, flush=True)


def _append_jsonl(path: Path, obj: dict) -> None:
    with open(path, "a") as f:
        f.write(json.dumps(obj) + "\n")
        f.flush()


def _append_prompts(path: Path, obj: dict) -> None:
    # Each append is its own gzip member; the concatenation still reads as one file.
    with gzip.open(path, "at", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")


async def _call(session: ClientSession, tool: str, arguments: dict | None = None) -> dict:
    result = await session.call_tool(tool, arguments or {})
    if result.isError:
        text = result.content[0].text if result.content else ""
        raise ToolCallError(f"{tool!r} returned an error: {text[:300]}")
    if result.structuredContent is not None:
        return result.structuredContent
    try:
        return json.loads(result.content[0].text)
    except Exception as e:
        raise RuntimeError(f"could not parse {tool!r} result: {e} -- content={result.content!r}") from e


async def _read(session: ClientSession, tool: str, required: tuple, arguments: dict | None = None) -> dict:
    """Call a read tool; if the result is unparsable or lacks a required
    key, call once more, then give up with ReadFailure. An error entry from
    the server (nothing recorded yet) is passed through for the caller."""
    last = None
    for _ in range(2):
        try:
            result = await _call(session, tool, arguments)
        except Exception as e:
            last = e
            continue
        if isinstance(result, dict) and ("error" in result or all(k in result for k in required)):
            return result
        last = f"missing keys in {result!r}"[:200]
    raise ReadFailure(f"{tool}: {last}")


async def run_agent_session(
    *,
    idf_path=DEFAULT_IDF,
    epw_path=DEFAULT_EPW,
    output_dir,
    run_id: str,
    decision_interval_minutes: int,
    timeout_s: float,
    max_decisions: int,
    llm_agent: "LLMAgent | FakeLLMAgent",
    history_hours: int,
    fallback_controller=None,
    mode: str = "structured",
    plant: str = "native",
    climate: str = "mixed",
    season: str = "winter",
    seed: int = 0,
    period_days: float | None = None,
    warmup: bool = True,
    no_guardrail: bool = False,
    no_fallback: bool = False,
    faults: dict | None = None,
) -> dict:
    """Run one AI-controlled simulation to completion.

    Returns a report of how many decisions were made and how many came
    from the LLM rather than a fallback. Stops after max_decisions, or
    when the simulation goes quiet for STALL_TIMEOUT_S.
    """
    if no_fallback:
        fallback_controller = HoldLastController()
    fallback_controller = fallback_controller or RuleBasedController()

    def substitute(state: dict) -> tuple:
        """The runner-side replacement for a failed decision. A policy that
        returns None (hold last) means the setpoints already in force."""
        chosen = fallback_controller.decide(state)
        if chosen is None:
            held = state["current_setpoints"]
            chosen = (held["heating_c"], held["cooling_c"])
        return chosen

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "abms.mcp_server",
            "--idf",
            str(idf_path),
            "--epw",
            str(epw_path),
            "--run-id",
            run_id,
            "--output-dir",
            str(output_dir),
            "--decision-interval-minutes",
            str(decision_interval_minutes),
            "--timeout-s",
            str(timeout_s),
            "--plant",
            plant,
            "--climate",
            climate,
            "--season",
            season,
            "--seed",
            str(seed),
            *(["--no-guardrail"] if no_guardrail else []),
            *(["--no-fallback"] if no_fallback else []),
            *fault_args(faults),
        ],
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
    )

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / "agent_events.jsonl"
    prompts_path = out_dir / "prompts.jsonl.gz"
    events_path.unlink(missing_ok=True)
    prompts_path.unlink(missing_ok=True)

    # The model is loaded before the server starts, so the first decision does
    # not pay for it and no handshake deadline runs meanwhile.
    warmup_s = llm_agent.warmup() if warmup else None
    if warmup:
        _append_jsonl(events_path, {"event": "unload", **llm_agent.unloaded})
    metrics.write_run_config(
        out_dir,
        period_days=period_days,
        decision_interval_min=decision_interval_minutes,
        model=llm_agent.model,
        mode=mode,
        plant=plant,
        climate=climate,
        season=season,
        seed=seed,
        warmup_s=warmup_s,
        no_guardrail=no_guardrail,
        no_fallback=no_fallback,
        faults=faults or None,
        encoding=getattr(llm_agent, "encoding", None),
        precision=getattr(llm_agent, "precision", None),
        num_ctx=getattr(llm_agent, "num_ctx", None),
    )

    decisions_made = 0
    llm_decisions = 0
    fallback_decisions = 0
    native_decisions = 0
    native_fallback_decisions = 0
    skipped_decisions = 0
    last_sim_datetime = None
    skipped_at = None
    last_progress_at = time.monotonic()
    previous_feedback = None

    def log_event(sim_datetime, source, started, stats, **extra) -> None:
        event = {
            "sim_datetime": sim_datetime,
            "model": llm_agent.model,
            "source": source,
            "latency_s": round(time.monotonic() - started, 3),
            "llm_calls": stats["llm_calls"],
            "calls": stats["call_log"],
            "think_chars": stats["think_chars"],
            "truncated": stats["truncated"],
            "repair_used": stats["repair_used"],
            "parse_error": stats["parse_error"],
            "native_error_kind": None,
            "usage": stats["usage"],
            "ctx_overflow": stats["ctx_overflow"],
            "schema_rejected": False,
            "write_accepted": None,
            "late": False,
        }
        event.update(extra)
        _append_jsonl(events_path, event)
        if stats["calls"]:
            _append_prompts(prompts_path, {"sim_datetime": sim_datetime, "source": source, "calls": stats["calls"]})

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            _log(f"[agent_runner] session initialized -- run_id={run_id} target~{max_decisions} decisions mode={mode}")

            native_tools_spec = None
            native_system_prompt = None
            if mode == "native":
                tools_result = await session.list_tools()
                native_tools_spec = [_mcp_tool_to_ollama(t) for t in tools_result.tools]
                native_system_prompt = build_native_system_prompt(llm_agent.system_prompt)

            while decisions_made < max_decisions:
                try:
                    state = await _read(session, "get_building_state", STATE_KEYS)
                except ReadFailure as e:
                    _log(f"[agent_runner] ALERT: state read failed twice -- {e}")
                    if time.monotonic() - last_progress_at > STALL_TIMEOUT_S:
                        break
                    await asyncio.sleep(POLL_INTERVAL_S)
                    continue
                if state.get("sim_datetime") != last_sim_datetime:
                    last_sim_datetime = state.get("sim_datetime")
                    last_progress_at = time.monotonic()
                elif time.monotonic() - last_progress_at > STALL_TIMEOUT_S:
                    _log(
                        f"[agent_runner] no sim-time movement for {STALL_TIMEOUT_S}s at "
                        f"{last_sim_datetime} -- assuming the run has ended (or stalled) and disconnecting."
                    )
                    break

                if not state.get("awaiting_decision") or state.get("sim_datetime") == skipped_at:
                    await asyncio.sleep(POLL_INTERVAL_S)
                    continue

                started = time.monotonic()
                stats = new_stats()
                try:
                    goals = await _read(session, "get_goals_and_constraints", GOALS_KEYS)
                    raw = getattr(llm_agent, "encoding", None) == "raw"
                    history = await _read(
                        session,
                        "get_recent_history",
                        RAW_HISTORY_KEYS if raw else HISTORY_KEYS,
                        {"hours": history_hours, "raw": raw},
                    )
                except ReadFailure as e:
                    # No submit: the server's deadline fallback applies this decision.
                    _log(f"[agent_runner] ALERT: skipping decision at {state.get('sim_datetime')} -- {e}")
                    skipped_at = state.get("sim_datetime")
                    skipped_decisions += 1
                    decisions_made += 1
                    log_event(skipped_at, "skipped-read-failure", started, stats, parse_error=str(e)[:200])
                    continue

                source = None
                write_result = None
                schema_rejected = False
                native_attempted = False
                native_error_kind = None
                if mode == "native":
                    native_attempted = True
                    try:
                        native = await run_native_decision(
                            session,
                            native_tools_spec,
                            llm_agent.client,
                            llm_agent.model,
                            llm_agent.options,
                            native_system_prompt,
                            stats,
                            chat_kwargs=llm_agent.chat_kwargs,
                        )
                        source = "llm-native"
                        heating_c, cooling_c, reasoning = native["heating_c"], native["cooling_c"], native["reasoning"]
                        write_result = native["write_result"]
                        native_decisions += 1
                    except NativeToolCallError as e:
                        native_error_kind = e.kind
                        native_fallback_decisions += 1
                        _log(
                            f"[agent_runner] ALERT: native tool-calling failed at "
                            f"{state.get('sim_datetime')} -- {e.kind}: {e} -- falling back to structured mode "
                            "for this decision"
                        )

                if source is None:
                    fallback_reason = None
                    try:
                        decision = llm_agent.propose(state, goals, history, previous_feedback=previous_feedback)
                        heating_c, cooling_c, reasoning = decision.heating_c, decision.cooling_c, decision.reasoning
                        source = "structured-after-native-failure" if native_attempted else "llm"
                    except OllamaUnavailableError as e:
                        source, fallback_reason = "fallback-ollama-unavailable", str(e)
                    except DecisionParseError as e:
                        source, fallback_reason = "fallback-malformed-output", str(e)
                    merge_stats(stats, llm_agent.last_stats)

                    if source in ("fallback-ollama-unavailable", "fallback-malformed-output"):
                        _log(f"[agent_runner] ALERT: {source} at {state.get('sim_datetime')} -- {fallback_reason}")
                        heating_c, cooling_c = substitute(state)
                        reasoning = f"[{source}] {fallback_reason}"
                        fallback_decisions += 1
                    else:
                        llm_decisions += 1

                if write_result is None:
                    try:
                        write_result = await _call(
                            session,
                            "set_zone_setpoints",
                            {"heating_c": heating_c, "cooling_c": cooling_c, "reasoning": reasoning},
                        )
                    except ToolCallError as e:
                        # The tool's argument ranges rejected the model's numbers: an
                        # invalid output, so the runner-side substitute is submitted.
                        _log(f"[agent_runner] ALERT: write rejected at {state.get('sim_datetime')} -- {e}")
                        stats["parse_error"] = stats["parse_error"] or str(e)[:300]
                        source = "fallback-malformed-output"
                        schema_rejected = True
                        heating_c, cooling_c = substitute(state)
                        reasoning = f"[{source}] {e}"
                        fallback_decisions += 1
                        llm_decisions -= 1
                        write_result = await _call(
                            session,
                            "set_zone_setpoints",
                            {"heating_c": heating_c, "cooling_c": cooling_c, "reasoning": reasoning},
                        )
                decisions_made += 1
                last_progress_at = time.monotonic()
                previous_feedback = write_result
                accepted = bool(write_result.get("accepted"))
                log_event(
                    state.get("sim_datetime"),
                    source,
                    started,
                    stats,
                    native_error_kind=native_error_kind,
                    schema_rejected=schema_rejected,
                    write_accepted=accepted,
                    late=not accepted,
                )

                applied = write_result.get("applied") or {}
                _log(
                    f"[{state.get('sim_datetime')}] occupied={state.get('occupied')} source={source}\n"
                    f"  reasoning: {reasoning}\n"
                    f"  requested: heating={heating_c:.1f} cooling={cooling_c:.1f}"
                    f"  applied: heating={applied.get('heating_c')} cooling={applied.get('cooling_c')}"
                    f"  guardrail_notes={write_result.get('guardrail_notes')}"
                )

    _log(
        f"[agent_runner] done -- {decisions_made} decisions "
        f"({llm_decisions} llm, {fallback_decisions} runner-side fallback, "
        f"{native_decisions} llm-native, {native_fallback_decisions} native->structured fallback, "
        f"{skipped_decisions} skipped)"
    )
    return {
        "run_id": run_id,
        "mode": mode,
        "decisions_made": decisions_made,
        "llm_decisions": llm_decisions,
        "fallback_decisions": fallback_decisions,
        "native_decisions": native_decisions,
        "native_fallback_decisions": native_fallback_decisions,
        "skipped_decisions": skipped_decisions,
        "warmup_s": warmup_s,
    }


def build_llm_agent(overrides: dict | None = None) -> tuple[LLMAgent, int, str]:
    """Build the LLMAgent from config.

    history_hours and mode are returned separately because they belong to
    the runner, not to the agent's constructor. The per-model `models` map
    supplies `think` unless an override sets it.
    """
    cfg = config.llm_agent_config()
    cfg.update(overrides or {})
    history_hours = cfg.pop("history_hours")
    mode = cfg.pop("mode", "structured")
    models = cfg.pop("models", None) or {}
    per_model = dict(models.get(cfg["model"], {}))
    think = per_model.pop("think", None)
    if think is not None:
        cfg.setdefault("think", think)
    if per_model:
        # Sampling settings the model's vendor recommends (temperature, top_p, top_k).
        cfg.setdefault("sampling", per_model)
    return LLMAgent(**cfg), history_hours, mode


def llm_overrides(args) -> dict:
    """Command-line values that replace config for the LLM agent. The run seed
    is always passed on, so the Ollama sampling is repeatable."""
    overrides = {"seed": args.seed, "encoding": args.encoding, "precision": args.precision}
    if getattr(args, "model", None):
        overrides["model"] = args.model
    if args.num_ctx:
        overrides["num_ctx"] = args.num_ctx
    if args.request_timeout_s:
        overrides["request_timeout_s"] = args.request_timeout_s
    if args.no_fallback:
        overrides["max_repair_retries"] = 0
    return overrides


def run(argv=None) -> dict:
    """Parse the command line, run one session and return its report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--idf", default=str(DEFAULT_IDF))
    parser.add_argument("--epw", default=str(DEFAULT_EPW))
    parser.add_argument("--run-id", default="ai")
    parser.add_argument("--output-dir", default=str(REPO_ROOT / "runs" / "ai_session" / "ai"))
    parser.add_argument("--decision-interval-minutes", type=int, default=None)
    parser.add_argument("--timeout-s", type=float, default=None)
    parser.add_argument("--period-days", type=float, required=True, help="Sim days covered by --idf's RunPeriod.")
    parser.add_argument(
        "--mode",
        choices=["structured", "native"],
        default=None,
        help="Overrides llm_agent.mode in config/default.yaml.",
    )
    parser.add_argument("--plant", choices=["native", "sinergym"], default="native")
    parser.add_argument("--climate", choices=["hot", "mixed", "cool", "chicago"], default="mixed")
    parser.add_argument("--season", choices=["winter", "summer"], default="winter")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--model", default=None, help="Ollama model tag. Overrides llm_agent.model and OLLAMA_MODEL.")
    parser.add_argument("--fake-llm", action="store_true", help="Answer with the rule-based decision; no Ollama.")
    parser.add_argument("--request-timeout-s", type=float, default=None, help="Overrides llm_agent.request_timeout_s.")
    parser.add_argument("--no-guardrail", action="store_true", help="Apply requests unclamped; log the rules that would fire.")
    parser.add_argument("--no-fallback", action="store_true", help="No repair retry and no substitute policy: hold the last setpoints.")
    parser.add_argument("--encoding", choices=ENCODINGS, default="json_pretty", help="How the telemetry is written in the prompt.")
    parser.add_argument("--precision", type=int, default=None, help="Round floats in the prompt to this many decimals.")
    parser.add_argument("--num-ctx", type=int, default=None, help="Overrides llm_agent.num_ctx.")
    parser.add_argument("--no-warmup", action="store_true", help="Skip the throwaway model-load call before the run.")
    parser.add_argument("--fault-latency-s", type=float, default=None, help="Server waits this long before accepting each write.")
    parser.add_argument("--fault-timeout-p", type=float, default=None, help="Probability that the server drops a write.")
    parser.add_argument("--fault-malformed-p", type=float, default=None, help="Probability that a state read lacks its main fields.")
    parser.add_argument("--fault-stale-p", type=float, default=None, help="Probability that a state read shows older sensor values.")
    parser.add_argument("--fault-seed", type=int, default=None, help="Seed for the fault draws (default --seed).")
    args = parser.parse_args(argv)
    if args.fake_llm and args.mode == "native":
        parser.error("--fake-llm only supports structured mode")

    cfg = config.load()
    decision_interval = args.decision_interval_minutes or cfg["decision_interval_minutes"]["llm"]
    if args.fake_llm:
        llm_agent, history_hours, config_mode = FakeLLMAgent(args.encoding, args.precision), cfg["llm_agent"]["history_hours"], "structured"
    else:
        llm_agent, history_hours, config_mode = build_llm_agent(llm_overrides(args))
    mode = args.mode or config_mode
    # Native mode needs the longer timeout; structured keeps its own default.
    timeout_s = args.timeout_s if args.timeout_s is not None else (NATIVE_TIMEOUT_S if mode == "native" else STRUCTURED_TIMEOUT_S)
    max_decisions = expected_decision_count(args.period_days, decision_interval) + 2  # small buffer

    return asyncio.run(
        run_agent_session(
            idf_path=args.idf,
            epw_path=args.epw,
            output_dir=args.output_dir,
            run_id=args.run_id,
            decision_interval_minutes=decision_interval,
            timeout_s=timeout_s,
            max_decisions=max_decisions,
            llm_agent=llm_agent,
            history_hours=history_hours,
            mode=mode,
            plant=args.plant,
            climate=args.climate,
            season=args.season,
            seed=args.seed,
            period_days=args.period_days,
            warmup=not args.no_warmup,
            no_guardrail=args.no_guardrail,
            no_fallback=args.no_fallback,
            faults={k: getattr(args, f"fault_{k}") for k in FAULT_FLAGS if getattr(args, f"fault_{k}") is not None},
        )
    )


def main(argv=None) -> int:
    print(json.dumps(run(argv), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
