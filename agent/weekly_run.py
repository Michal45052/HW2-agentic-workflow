"""The weekly run - what the Kubernetes CronJob starts every Sunday at 20:00.

    uv run python -m agent.weekly_run                  # orders for next ISO week
    uv run python -m agent.weekly_run --week 2026-W52  # a given week
    uv run python -m agent.weekly_run --force          # redo a draft that awaits approval

The trigger carries no data - only "it is Sunday evening". Everything else
comes from the database through the MCP server.

What the CODE does around the model (the agent never decides these):
  1. start_run      - refuses a run when the week is already ordered (rule: one
                      order per week) or a draft already waits for the chef.
                      A CronJob that fires twice, or a retried Job, is harmless.
  2. the agent      - with limits on model calls, tool calls and wall time.
                      Tools come from TWO MCP servers: "restaurant" (ours, HTTP)
                      and "fetch" (the existing mcp-server-fetch, stdio subprocess)
                      for public holidays. If "fetch" cannot start, the run goes on.
                      Progress is stored through add_run_events -> the web shows it live.
  3. verification   - the run counts as done only if a draft really is in the DB.
  4. finish_run     - records done / failed. Exit code 1 lets the Job retry.

Exit codes: 0 = draft saved or run correctly refused, 1 = failed (Job may retry).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from contextlib import AsyncExitStack
from datetime import date, datetime

from langchain_core.messages import AIMessage, ToolMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools

from agent.agent import RECURSION_LIMIT, build_agent, task_message
from agent.model import model_name

MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8050/mcp")
AGENT_TIMEOUT_S = int(os.environ.get("AGENT_TIMEOUT_S", "900"))
FETCH_MCP = os.environ.get("FETCH_MCP", "1") != "0"   # second MCP server on/off
CONNECT_ATTEMPTS = 3

# Progress for the web UI: log() buffers events, flush_events() stores them via MCP.
EVENTS: list[dict] = []
EVENT_KIND = {"start": "start", "todo": "plan", "delegate": "subagent", "tool": "tool", "result": "result",
              "ERROR": "error", "FAILED": "error", "STOP": "end", "done": "end", "report": "result",
              "warning": "info"}


def log(kind: str, text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {kind:<9} {text}", flush=True)
    EVENTS.append({"kind": EVENT_KIND.get(kind, "info"), "text": text if kind not in ("warning", "report") else f"{kind}: {text}",
                   "ts": datetime.now().isoformat(timespec="seconds")})


async def flush_events(session, week: str) -> None:
    """Store buffered progress events. Progress reporting must never break the run."""
    if not EVENTS:
        return
    batch = EVENTS[:]
    EVENTS.clear()
    try:
        await call(session, "add_run_events", week=week, events=batch)
    except Exception as e:  # noqa: BLE001
        print(f"(průběh se nepodařilo uložit: {e})", flush=True)


def next_iso_week(today: date | None = None) -> str:
    from datetime import timedelta

    d = (today or date.today()) + timedelta(days=7)
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


async def call(session, tool: str, **args) -> dict:
    """Call an MCP tool from CODE (no model) and return its structured result."""
    result = await session.call_tool(tool, args)
    if result.isError:
        raise RuntimeError(f"{tool}: {result.content[0].text if result.content else 'error'}")
    if result.structuredContent is not None:
        return result.structuredContent.get("result", result.structuredContent)
    return json.loads(result.content[0].text)


def describe_call(name: str, args: dict) -> None:
    """Print one tool call readably. Models send arguments in varying shapes (a todo
    may be a dict or a plain string), so nothing here assumes a type."""
    if name == "task":
        log("delegate", f"-> {args.get('subagent_type')}: {str(args.get('description'))[:120]}")
    elif name == "write_todos":
        todos = args.get("todos", [])
        for todo in todos if isinstance(todos, list) else [todos]:
            if isinstance(todo, dict):
                log("todo", f"[{todo.get('status', '')}] {todo.get('content', '')}")
            else:
                log("todo", str(todo)[:120])
    elif name == "draft_order":
        lines = args.get("lines", [])
        log("tool", f"draft_order(week={args.get('week')}, lines={len(lines) if isinstance(lines, list) else '?'})")
    else:
        log("tool", f"{name}({json.dumps(args, ensure_ascii=False, default=str)[:120]})")


async def stream_agent(agent, week: str, session=None) -> dict:
    """Run the agent and print its progress (tool calls, delegations, errors) as it goes."""
    final = {}
    seen: set[str] = set()
    async for step in agent.astream(
        {"messages": [{"role": "user", "content": task_message(week)}]},
        stream_mode="values",
        config={"recursion_limit": RECURSION_LIMIT},
    ):
        final = step
        msg = step["messages"][-1]
        # "values" re-emits the same last message after every middleware node - print it once
        key = msg.id or str(id(msg))
        if key in seen:
            continue
        seen.add(key)
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                try:
                    describe_call(tc["name"], tc["args"])
                except Exception:  # noqa: BLE001 - progress output must never break the run
                    log("tool", f"{tc['name']}({str(tc['args'])[:120]})")
        elif isinstance(msg, ToolMessage):
            status = getattr(msg, "status", "success")
            text = str(msg.content).replace("\n", " ")
            log("ERROR" if status == "error" else "result", f"{msg.name}: {text[:160]}")
        if session is not None:
            await flush_events(session, week)
    return final


async def run(week: str, force: bool) -> int:
    client = MultiServerMCPClient({
        "restaurant": {"transport": "streamable_http", "url": MCP_URL},
        # The second, existing MCP server: started as a subprocess with the same Python.
        "fetch": {"transport": "stdio", "command": sys.executable, "args": ["-m", "mcp_server_fetch"]},
    })

    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            async with client.session("restaurant") as session:
                try:
                    return await run_in_session(client, session, week, force)
                finally:
                    await flush_events(session, week)
        except* (OSError, ConnectionError) as group:  # MCP server down / unreachable
            log("ERROR", f"MCP server {MCP_URL} nedostupný (pokus {attempt}/{CONNECT_ATTEMPTS}): {group.exceptions[0]}")
        except* Exception as group:
            first = group.exceptions[0]
            if "ConnectError" in type(first).__name__ or "connect" in str(first).lower():
                log("ERROR", f"MCP server {MCP_URL} nedostupný (pokus {attempt}/{CONNECT_ATTEMPTS}): {first}")
            else:
                raise
        await asyncio.sleep(2 ** attempt)
    log("FAILED", "MCP server se nepodařilo kontaktovat. Job skončí chybou a Kubernetes ho zopakuje (backoffLimit).")
    return 1


async def load_fetch_tools(stack: AsyncExitStack, client) -> list:
    """Start the second MCP server. Optional: on failure the agent runs without it."""
    if not FETCH_MCP:
        log("warning", "druhý MCP server 'fetch' vypnut (FETCH_MCP=0) - svátky se neověří")
        return []
    try:
        session = await stack.enter_async_context(client.session("fetch"))
        tools = [t for t in await load_mcp_tools(session) if t.name == "fetch"]
        log("start", f"druhý MCP server 'fetch' připojen ({len(tools)} nástroj)")
        return tools
    except Exception as e:  # noqa: BLE001
        log("warning", f"druhý MCP server 'fetch' nedostupný ({type(e).__name__}: {e}) - svátky se neověří")
        return []


async def run_in_session(client, session, week: str, force: bool) -> int:
    log("start", f"týdenní běh pro {week}, model {model_name()}, MCP {MCP_URL}")
    gate = await call(session, "start_run", week=week, force=force)
    if not gate["allowed"]:
        log("STOP", f"běh se neprovede: {gate['reason']}")
        return 0
    log("start", f"pokus č. {gate['attempt']}")

    async with AsyncExitStack() as stack:
        tools = await load_mcp_tools(session) + await load_fetch_tools(stack, client)
        await flush_events(session, week)
        agent = build_agent(tools)
        try:
            final = await asyncio.wait_for(stream_agent(agent, week, session), timeout=AGENT_TIMEOUT_S)
        except TimeoutError:
            final = None
            failure = f"časový limit {AGENT_TIMEOUT_S} s"
        except Exception as e:  # model API down, recursion limit, ...
            final = None
            failure = f"{type(e).__name__}: {e}"
    if final is None:
        await call(session, "finish_run", week=week, status="failed", message=failure)
        log("FAILED", failure)
        return 1
    report = final.get("structured_response")
    if report is not None:
        log("report", json.dumps(report.model_dump(), ensure_ascii=False, indent=2))

    # Code verifies the outcome - the model saying "done" is not enough.
    try:
        order = await call(session, "get_order", week=week)
    except RuntimeError:
        order = None
    if not order or order["status"] != "draft":
        msg = "agent skončil bez uloženého návrhu" if not order else f"objednávka je ve stavu {order['status']}"
        await call(session, "finish_run", week=week, status="failed", message=msg)
        log("FAILED", msg)
        return 1
    await call(session, "finish_run", week=week, status="done",
               message=f"{len(order['lines'])} řádků, {order['total_czk']} Kč, varování: {len(order['warnings'])}")
    log("done", f"návrh {week}: {len(order['lines'])} řádků, {order['total_czk']:.0f} Kč bez DPH, "
                f"varování {len(order['warnings'])} -> čeká na schválení šéfkuchařem")
    for w in order["warnings"]:
        log("warning", w)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Týdenní návrh objednávky surovin (CronJob).")
    parser.add_argument("--week", help="ISO týden, např. 2026-W52 (výchozí: příští týden)")
    parser.add_argument("--force", action="store_true", help="přepracovat návrh, který čeká na schválení")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(asyncio.run(run(args.week or next_iso_week(), args.force)))


if __name__ == "__main__":
    main()
