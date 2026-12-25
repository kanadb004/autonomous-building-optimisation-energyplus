"""Replay saved prompts through each model and record per-call latency.

Requests use the sweep's settings (reply schema, per-model sampling, reply cap,
thinking off where configured). Each model is loaded with a warm-up call first;
the client timeout is long enough for a cold load, and the run stops if a
measured call still had to load the model.
A model already complete in the output CSV is skipped.

Prompt files are prompts.jsonl.gz files from a run; with more than one file the
same number of prompts is taken from each.

Usage: PYTHONPATH=src python scripts/paper/latency_bench.py --host http://127.0.0.1:11434 \\
           --prompts prompts.jsonl.gz --out DIR MODEL [MODEL ...]
"""

import argparse
import csv
import gzip
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from abms import metrics  # noqa: E402
from abms.agent_runner import build_llm_agent  # noqa: E402
from abms.controllers.llm_agent import REPLY_SCHEMA, strip_think  # noqa: E402
from abms.decision_parsing import DecisionParseError, parse_decision  # noqa: E402

# A cold load of a large model can outlast the sweep's request timeout.
TIMEOUT_S = 900
MAX_LOAD_NS = 5e9

COLUMNS = [
    "model", "index", "sim_datetime", "latency_s", "prompt_eval_count", "prompt_eval_duration",
    "eval_count", "eval_duration", "done_reason", "think_chars", "parsed", "prompts_sha256",
]
SUMMARY_COLUMNS = [
    "model", "calls", "latency_p50_s", "latency_p95_s", "latency_p99_s", "prompt_eval_count_p50",
    "eval_count_p50", "prompt_eval_s_p50", "eval_s_p50", "parsed", "host", "gpu", "ollama", "digest",
]


def load_prompts(paths: list, n: int) -> list:
    """The first request of n saved decisions, shared evenly between the files."""
    share = -(-n // len(paths))
    out = []
    for path in paths:
        opener = gzip.open if str(path).endswith(".gz") else open
        with opener(path, "rt") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        out += [{"sim_datetime": r["sim_datetime"], "messages": r["calls"][0]["messages"]} for r in rows[:share]]
    return out[:n]


def prompts_hash(prompts: list) -> str:
    return hashlib.sha256(json.dumps(prompts, sort_keys=True).encode()).hexdigest()


def read_rows(path: Path) -> list:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, columns: list, rows: list) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def bench_model(agent, prompts: list, sha: str) -> list:
    agent.warmup()
    rows = []
    for i, prompt in enumerate(prompts):
        started = time.monotonic()
        response = agent.client.chat(
            model=agent.model, messages=prompt["messages"], format=REPLY_SCHEMA,
            keep_alive=agent.keep_alive, options=agent.options, **agent.chat_kwargs,
        )
        latency = time.monotonic() - started
        if (response.get("load_duration") or 0) > MAX_LOAD_NS:
            raise SystemExit(f"{agent.model}: call {i} had to load the model, the warm-up did not work")
        content, think_chars = strip_think(response["message"]["content"])
        try:
            parse_decision(content)
            parsed = 1
        except DecisionParseError:
            parsed = 0
        rows.append({
            "model": agent.model, "index": i, "sim_datetime": prompt["sim_datetime"], "latency_s": round(latency, 4),
            "prompt_eval_count": response.get("prompt_eval_count") or 0,
            "prompt_eval_duration": response.get("prompt_eval_duration") or 0,
            "eval_count": response.get("eval_count") or 0, "eval_duration": response.get("eval_duration") or 0,
            "done_reason": response.get("done_reason"), "think_chars": think_chars, "parsed": parsed,
            "prompts_sha256": sha,
        })
    return rows


def summarise(rows: list, info: dict) -> list:
    out = []
    for model in dict.fromkeys(r["model"] for r in rows):
        mine = [r for r in rows if r["model"] == model]
        q = lambda key, p, scale=1.0: round(metrics.percentile([float(r[key]) / scale for r in mine], p), 4)  # noqa: E731
        out.append({
            "model": model, "calls": len(mine), "latency_p50_s": q("latency_s", 50), "latency_p95_s": q("latency_s", 95),
            "latency_p99_s": q("latency_s", 99), "prompt_eval_count_p50": q("prompt_eval_count", 50),
            "eval_count_p50": q("eval_count", 50), "prompt_eval_s_p50": q("prompt_eval_duration", 50, 1e9),
            "eval_s_p50": q("eval_duration", 50, 1e9), "parsed": sum(int(r["parsed"]) for r in mine),
            "host": info["host"], "gpu": info["gpu"], "ollama": info["ollama"], "digest": info["digests"].get(model, ""),
        })
    return out


def gpu_name() -> str:
    try:
        cmd = ["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip().splitlines()[0]
    except Exception:
        return ""


def ollama_info(url: str, client, models: list) -> tuple:
    """The server version and each model's digest."""
    version = json.load(urllib.request.urlopen(f"{url}/api/version", timeout=10))["version"]
    digests = {m.model: m.digest for m in client.list().models}
    return version, {m: digests.get(m) or digests.get(f"{m}:latest") or "" for m in models}


def run(models: list, prompts: list, out: Path, host_url: str, make_agent, info: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    raw_path = out / "latency_bench.csv"
    sha = prompts_hash(prompts)
    rows = read_rows(raw_path)
    if any(r["prompts_sha256"] != sha for r in rows):
        raise SystemExit(f"{raw_path} was made from other prompts; use a new output folder")
    done = {m for m in models if sum(r["model"] == m for r in rows) >= len(prompts)}
    for model in models:
        if model in done:
            print(f"{model}: already done", flush=True)
            continue
        print(f"{model}: {len(prompts)} calls", flush=True)
        rows = [r for r in rows if r["model"] != model] + bench_model(make_agent(model, host_url), prompts, sha)
        write_csv(raw_path, COLUMNS, rows)
        summary_path = out / "latency_bench_summary.csv"
        new = summarise([r for r in rows if r["model"] == model], info)
        write_csv(summary_path, SUMMARY_COLUMNS, [s for s in read_rows(summary_path) if s["model"] != model] + new)
        print(json.dumps(new[0]), flush=True)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("models", nargs="+")
    p.add_argument("--host", default="http://127.0.0.1:11434")
    p.add_argument("--prompts", nargs="+", required=True)
    p.add_argument("--n", type=int, default=50)
    p.add_argument("--out", required=True)
    args = p.parse_args(argv)
    prompts = load_prompts(args.prompts, args.n)

    def make_agent(model, url):
        return build_llm_agent({"model": model, "host": url, "seed": 0, "request_timeout_s": TIMEOUT_S})[0]

    probe = make_agent(args.models[0], args.host)
    version, digests = ollama_info(args.host, probe.client, args.models)
    info = {"host": platform.node(), "gpu": gpu_name(), "ollama": version, "digests": digests}
    run(args.models, prompts, Path(args.out), args.host, make_agent, info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
