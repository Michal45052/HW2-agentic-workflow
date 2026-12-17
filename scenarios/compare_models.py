"""Bonus: the same test scenarios run with different models (local vs cloud).

    # MCP server must run (uv run python -m mcp_server.server); for local models Ollama too.
    uv run python -m scenarios.compare_models
    uv run python -m scenarios.compare_models --models anthropic:claude-haiku-5-5 local:qwen3-14b-32k --scenarios 1 2 3

For every model x scenario it runs the real weekly run (agent + both MCP servers)
and records: scenario checks passed, wall time, model calls, tool calls, tool
errors and tokens. Results: var/compare/results.json (+ one log per run) and a
Markdown table on stdout for the README.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import time
from contextvars import ContextVar
from pathlib import Path

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook

from agent import weekly_run
from scenarios import run_scenario

OUT = Path("var/compare")
DEFAULT_MODELS = ["anthropic:claude-haiku-5-5", "local:qwen3-14b-32k"]
SCENARIOS = {"1": run_scenario.scenario_1, "2": run_scenario.scenario_2, "3": run_scenario.scenario_3}
# USD per 1M tokens (input, output) - for the cost estimate only. Local = electricity only.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0)}


class RunStats(BaseCallbackHandler):
    """Counts every model call and tool call of the run - sub-agents included."""

    def __init__(self) -> None:
        self.model_calls = self.tool_calls = self.tool_errors = 0
        self.input_tokens = self.output_tokens = 0

    def on_llm_end(self, response, **kwargs) -> None:
        self.model_calls += 1
        for gen in (g for gens in response.generations for g in gens):
            usage = getattr(getattr(gen, "message", None), "usage_metadata", None) or {}
            self.input_tokens += usage.get("input_tokens", 0)
            self.output_tokens += usage.get("output_tokens", 0)

    def on_tool_start(self, serialized, input_str, **kwargs) -> None:
        self.tool_calls += 1

    def on_tool_end(self, output, **kwargs) -> None:
        # MCP / middleware errors come back as ToolMessage(status="error"), not as exceptions
        if getattr(output, "status", None) == "error":
            self.tool_errors += 1

    def on_tool_error(self, error, **kwargs) -> None:
        self.tool_errors += 1


_stats_var: ContextVar[RunStats | None] = ContextVar("compare_run_stats", default=None)
register_configure_hook(_stats_var, inheritable=True)


class Tee(io.TextIOBase):
    def __init__(self, *streams) -> None:
        self.streams = streams

    def write(self, s: str) -> int:
        for st in self.streams:
            st.write(s)
        return len(s)

    def flush(self) -> None:
        for st in self.streams:
            st.flush()


def run_one(model: str, scenario: str) -> dict:
    os.environ["LLM_MODEL"] = model  # agent.model.get_model() reads it when the agent is built
    # A 14B model on one GPU is ~10x slower than the API - give it more wall time.
    weekly_run.AGENT_TIMEOUT_S = 3600 if model.startswith("local:") else 900
    log_path = OUT / f"{model.replace(':', '_').replace('/', '_')}_s{scenario}.log"
    stats = RunStats()
    token = _stats_var.set(stats)
    start = time.monotonic()
    with open(log_path, "w", encoding="utf-8") as log:
        buf = io.StringIO()
        with contextlib.redirect_stdout(Tee(log, buf)):
            try:
                ok = SCENARIOS[scenario]()
            except Exception as e:  # noqa: BLE001 - one broken run must not stop the comparison
                print(f"EXCEPTION {type(e).__name__}: {e}")
                ok = False
    _stats_var.reset(token)
    out = buf.getvalue()
    checks_pass, checks_fail = out.count("  PASS  "), out.count("  FAIL  ")
    price = PRICES.get(model.split(":", 1)[-1])
    cost = (stats.input_tokens * price[0] + stats.output_tokens * price[1]) / 1e6 if price else 0.0
    return {
        "model": model, "scenario": scenario, "ok": ok,
        "checks": f"{checks_pass}/{checks_pass + checks_fail}",
        "seconds": round(time.monotonic() - start),
        "model_calls": stats.model_calls, "tool_calls": stats.tool_calls, "tool_errors": stats.tool_errors,
        "input_tokens": stats.input_tokens, "output_tokens": stats.output_tokens,
        "cost_usd": round(cost, 3), "log": str(log_path),
    }


def table(results: list[dict]) -> str:
    head = ("| Model | Scénář | Výsledek | Kontroly | Čas | Volání modelu | Volání nástrojů (chyby) "
            "| Tokeny vstup / výstup | Cena |\n|:--|:--|:--|:--|--:|--:|--:|--:|--:|")
    rows = [
        f"| `{r['model']}` | {r['scenario']} | {'✅ OK' if r['ok'] else '❌ nesplněno'} | {r['checks']} "
        f"| {r['seconds'] // 60} min {r['seconds'] % 60} s | {r['model_calls']} | {r['tool_calls']} ({r['tool_errors']}) "
        f"| {r['input_tokens']:,} / {r['output_tokens']:,} | {'$' + format(r['cost_usd'], '.3f') if r['cost_usd'] else '0 (lokálně)'} |"
        .replace(",", "\u00a0")
        for r in results
    ]
    return "\n".join([head, *rows])


def main() -> None:
    parser = argparse.ArgumentParser(description="Porovnání modelů na stejných scénářích.")
    parser.add_argument("--models", nargs="+", default=DEFAULT_MODELS)
    parser.add_argument("--scenarios", nargs="+", default=list(SCENARIOS), choices=list(SCENARIOS))
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    OUT.mkdir(parents=True, exist_ok=True)
    results_path = OUT / "results.json"
    results = json.loads(results_path.read_text(encoding="utf-8")) if results_path.exists() else []
    for model in args.models:
        for scenario in args.scenarios:
            print(f"=== {model} / scénář {scenario} ...", flush=True)
            r = run_one(model, scenario)
            results = [x for x in results if (x["model"], x["scenario"]) != (model, scenario)] + [r]
            results_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"    {'OK' if r['ok'] else 'NESPLNĚNO'}  {r['checks']} kontrol, {r['seconds']} s, "
                  f"{r['model_calls']} volání modelu, {r['tool_calls']} nástrojů, ${r['cost_usd']}", flush=True)
    print()
    print(table(sorted(results, key=lambda r: (r["model"], r["scenario"]))))


if __name__ == "__main__":
    main()
