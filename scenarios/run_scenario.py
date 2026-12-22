"""The 4 test scenarios of the homework, end to end (locally).

Start the MCP server first (`uv run python -m mcp_server.server`), then:

    uv run python -m scenarios.run_scenario 1    # běžný týden                        (LLM)
    uv run python -m scenarios.run_scenario 2    # vyprodaná smetana -> náhrada + RAG  (LLM)
    uv run python -m scenarios.run_scenario 3    # katalog 2x selže -> agent reaguje   (LLM)
    uv run python -m scenarios.run_scenario 3b   # MCP server nedostupný -> exit 1     (bez LLM)
    uv run python -m scenarios.run_scenario 4    # už odesláno -> pravidlo zastaví běh  (bez LLM)

Each scenario reseeds the database (the MCP server keeps running - it owns
the same SQLite file), runs the weekly run exactly as the CronJob does and
then CHECKS the result in the database, printing PASS / FAIL per expectation.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import date

from agent import weekly_run
from mcp_server import db, logic, seed

TODAY = date.today()
WEEK = db.next_week(TODAY)


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{(' - ' + detail) if detail else ''}")
    return ok


def reseed(scenario: str) -> None:
    with db.connect() as conn:
        info = seed.seed(conn, TODAY, scenario)
    print(f"== data: {info} ({seed.SCENARIOS[scenario]})")


def run_weekly(force: bool = False) -> int:
    print(f"== weekly run for {WEEK} (as the CronJob)")
    code = asyncio.run(weekly_run.run(WEEK, force))
    print(f"== exit code {code}")
    return code


def order_or_none(conn) -> dict | None:
    try:
        return logic.get_order(conn, WEEK)
    except logic.ToolFailure:
        return None


def scenario_1() -> bool:
    reseed("base")
    code = run_weekly()
    with db.connect() as conn:
        o = order_or_none(conn)
        run = dict(conn.execute("SELECT * FROM runs WHERE week = ?", (WEEK,)).fetchone() or {})
        sent = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        events = conn.execute("SELECT COUNT(*) FROM run_events WHERE week = ?", (WEEK,)).fetchone()[0]
        closures = logic.get_closed_days(conn, WEEK)
    results = [
        check("exit code 0", code == 0),
        check("průběh běhu uložen pro web", events > 5, f"{events} událostí"),
        check("návrh uložen ve stavu draft", bool(o) and o["status"] == "draft"),
        check("běh zaevidován jako done", run.get("status") == "done", run.get("message", "")),
        check("nic se neodeslalo (čeká na šéfkuchaře)", sent == 0),
    ]
    if o:
        results.append(check("souhrn cituje zdroje", "[zdroj:" in o["summary"]))
        results.append(check("bez varování o nepokryté potřebě",
                             not any(w.startswith("Chybí řádek") for w in o["warnings"]), "; ".join(o["warnings"])))
        if WEEK.endswith("-W52"):  # Christmas week: holidays come from the second MCP server (fetch)
            days = [c["day"][-5:] for c in closures["closed_days"]]
            results.append(check("svátky z MCP 'fetch' uloženy jako zavírací dny", {"12-24", "12-25", "12-26"} <= set(days),
                                 f"{days}, otevřeno {closures['open_share_pct']} % běžného prodeje"))
        print(f"  info: {len(o['lines'])} řádků, {o['total_czk']:.0f} Kč, dodavatelé: "
              f"{', '.join(s['supplier'] for s in o['suppliers'])}")
    return all(results)


def scenario_2() -> bool:
    reseed("cream-out")
    code = run_weekly()
    with db.connect() as conn:
        o = order_or_none(conn)
    results = [check("exit code 0", code == 0), check("návrh uložen", bool(o))]
    if o:
        subs = [l for l in o["lines"] if l["substitute_for"]]
        names = [l["ingredient"] for l in o["lines"]]
        results += [
            check("smetana nahrazena povolenou náhradou",
                  any(l["ingredient"] == "Smetana ke šlehání 33 %" and "Smetana na vaření" in l["substitute_for"] for l in subs),
                  ", ".join(f"{l['substitute_for']} -> {l['ingredient']}" for l in subs)),
            check("žádná sójová náhrada (nový alergen)", "Sójová alternativa smetany" not in names),
            check("souhrn cituje dokumenty", "[zdroj:" in o["summary"]),
        ]
    return all(results)


def scenario_3() -> bool:
    reseed("catalog-down")
    code = run_weekly()
    with db.connect() as conn:
        o = order_or_none(conn)
        remaining = conn.execute("SELECT remaining FROM faults WHERE tool='search_catalog'").fetchone()[0]
    return all([
        check("služba opravdu selhala (2 chybná volání spotřebována)", remaining == 0),
        check("agent se zotavil a návrh uložil", code == 0 and bool(o)),
    ])


def scenario_3b() -> bool:
    reseed("base")
    weekly_run.MCP_URL = "http://127.0.0.1:9/mcp"  # nothing listens there
    weekly_run.CONNECT_ATTEMPTS = 2
    code = run_weekly()
    return check("nedostupný MCP server -> exit code 1 (Job to zopakuje)", code == 1)


def scenario_4() -> bool:
    reseed("base")
    with db.connect() as conn:
        # A draft exists, the chef approved it and it was sent on Monday.
        lines = []
        for item in logic.forecast_needs(conn, WEEK)["items"]:
            if item["to_order"] > 0:
                o = next(x for x in logic.search_catalog(conn, str(item["ingredient_id"]))["offers"] if x["available"])
                lines.append({"catalog_id": o["catalog_id"], "packs": int(-(-item["to_order"] // o["pack_size"])), "reason": "pondělní objednávka"})
        logic.draft_order(conn, WEEK, lines, "Návrh z běžného běhu agenta (připraveno scénářem 4) [zdroj: smernice_objednavani.md › Výpočet množství].")
        logic.approve_order(conn, WEEK, "Šéfkuchař Dvořák")
        logic.send_order(conn, WEEK)
        sent_before = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
    print("== objednávka týdne je schválená a odeslaná; CronJob se spustí znovu (retry / ruční spuštění)")
    code = run_weekly()
    code_forced = run_weekly(force=True)
    with db.connect() as conn:
        orders = conn.execute("SELECT COUNT(*) FROM orders WHERE week = ?", (WEEK,)).fetchone()[0]
        sent_after = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        run = dict(conn.execute("SELECT * FROM runs WHERE week = ?", (WEEK,)).fetchone())
        try:
            logic.draft_order(conn, WEEK, lines, "Pokus o druhou objednávku ve stejném týdnu.")
            tool_blocked = False
        except logic.ToolFailure as e:
            tool_blocked, msg = True, str(e)
    return all([
        check("běh zastaven pravidlem (i s --force), agent se vůbec nespustil", code == 0 and code_forced == 0 and run["status"] == "blocked", run["message"]),
        check("stále jen jedna objednávka týdne", orders == 1),
        check("dodavatelům nic neodešlo podruhé", sent_after == sent_before),
        check("i přímé volání draft_order pravidlo odmítne", tool_blocked, msg if tool_blocked else ""),
    ])


SCENARIOS = {"1": scenario_1, "2": scenario_2, "3": scenario_3, "3b": scenario_3b, "4": scenario_4}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    name = sys.argv[1] if len(sys.argv) > 1 else ""
    if name not in SCENARIOS:
        raise SystemExit(f"usage: python -m scenarios.run_scenario {{{'|'.join(SCENARIOS)}}}")
    ok = SCENARIOS[name]()
    print(f"\nSCÉNÁŘ {name}: {'OK' if ok else 'NESPLNĚNO'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
