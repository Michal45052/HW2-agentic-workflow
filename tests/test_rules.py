"""Deterministic tests of everything the CODE decides (no model, no network).

    uv run pytest
"""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from mcp_server import db, logic, rag, seed

TODAY = date(2026, 12, 20)  # a Sunday
WEEK = "2026-W52"


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "test.db")
    seed.seed(c, TODAY)
    rag.build_index(c)
    yield c
    c.close()


def offer(conn, ingredient: str, available_only: bool = True) -> dict:
    offers = logic.search_catalog(conn, ingredient)["offers"]
    return next(o for o in offers if o["available"] or not available_only)


def simple_lines(conn) -> list[dict]:
    """A valid draft: cheapest available offer for every ingredient that needs ordering."""
    lines = []
    for item in logic.forecast_needs(conn, WEEK)["items"]:
        if item["to_order"] <= 0:
            continue
        o = offer(conn, str(item["ingredient_id"]))
        packs = max(1, -(-item["to_order"] // o["pack_size"]))
        lines.append({"catalog_id": o["catalog_id"], "packs": int(packs), "reason": "test"})
    return lines


SUMMARY = "Testovací návrh objednávky na týden se zdůvodněním [zdroj: smernice_objednavani.md › Výpočet množství]."


# --- forecast (arithmetic is code, not the model) ---------------------------------


def test_forecast_flags_new_dish_and_subtracts_stock(conn):
    f = logic.forecast_needs(conn, WEEK)
    assert any("rizoto" in n.lower() for n in f["notes"])
    eggs = next(i for i in f["items"] if i["name"] == "Vejce")
    assert eggs["to_order"] == pytest.approx(eggs["required"] - eggs["stock"], abs=0.01)
    # palačinky are not on next week's menu -> tvaroh is not needed
    assert all(i["name"] != "Tvaroh" for i in f["items"])


def test_unknown_week_is_a_clear_error(conn):
    with pytest.raises(logic.ToolFailure, match="není v databázi menu"):
        logic.get_menu(conn, "2030-W01")


# --- allergen rule ----------------------------------------------------------------------


def test_substitute_adding_allergen_is_forbidden(conn):
    soy = logic.check_substitute(conn, "Smetana na vaření", "Sójová alternativa smetany", WEEK)
    assert soy["allowed"] is False
    assert any("sója" in d["new_allergens"] for d in soy["dishes"])
    cream = logic.check_substitute(conn, "Smetana na vaření", "Smetana ke šlehání", WEEK)
    assert cream["allowed"] is True


def test_draft_order_rejects_forbidden_substitute(conn):
    lines = simple_lines(conn)
    soy = offer(conn, "Sójová alternativa smetany")
    lines.append({"catalog_id": soy["catalog_id"], "packs": 5, "reason": "x", "substitute_for": "Smetana na vaření 31 %"})
    with pytest.raises(logic.ToolFailure, match="PRAVIDLO ALERGENŮ"):
        logic.draft_order(conn, WEEK, lines, SUMMARY)


def test_unavailable_item_is_rejected(conn):
    seed.seed(conn, TODAY, "cream-out")
    cream = offer(conn, "Smetana na vaření 31 %", available_only=False)
    assert cream["available"] is False
    with pytest.raises(logic.ToolFailure, match="vyprodan"):
        logic.draft_order(conn, WEEK, [{"catalog_id": cream["catalog_id"], "packs": 1, "reason": "x"}], SUMMARY)


# --- draft + warnings -------------------------------------------------------------------------


def test_draft_order_computes_prices_and_warns_about_gaps(conn):
    lines = simple_lines(conn)
    order = logic.draft_order(conn, WEEK, lines, SUMMARY)
    assert order["status"] == "draft"
    assert order["total_czk"] == pytest.approx(sum(l["line_total_czk"] for l in order["lines"]))
    assert not any(w.startswith("Chybí řádek") for w in order["warnings"])

    partial = logic.draft_order(conn, WEEK, lines[:-3], SUMMARY)  # same week -> overwrites the draft
    assert any(w.startswith("Chybí řádek") for w in partial["warnings"])
    assert conn.execute("SELECT COUNT(*) FROM orders WHERE week = ?", (WEEK,)).fetchone()[0] == 1


# --- one order per week / idempotency -----------------------------------------------------------


def test_only_one_order_per_week_and_send_is_idempotent(conn):
    logic.draft_order(conn, WEEK, simple_lines(conn), SUMMARY)
    with pytest.raises(logic.ToolFailure, match="jen schválenou"):
        logic.send_order(conn, WEEK)  # not approved yet -> cannot send
    logic.approve_order(conn, WEEK, "Šéfkuchař Test")
    first = logic.send_order(conn, WEEK)
    second = logic.send_order(conn, WEEK)
    assert first["emails"] and not first["already_sent"]
    assert second["already_sent"] and not second["emails"]
    assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == len(first["emails"])

    with pytest.raises(logic.ToolFailure, match="jen jedna objednávka"):
        logic.draft_order(conn, WEEK, simple_lines(conn), SUMMARY)
    gate = logic.start_run(conn, WEEK)
    assert gate["allowed"] is False and "jen jedna objednávka" in gate["reason"]


def test_repeated_cronjob_run_is_refused_while_draft_waits(conn):
    assert logic.start_run(conn, WEEK)["allowed"]
    logic.draft_order(conn, WEEK, simple_lines(conn), SUMMARY)
    logic.finish_run(conn, WEEK, "done")
    assert logic.start_run(conn, WEEK)["allowed"] is False
    assert logic.start_run(conn, WEEK, force=True)["allowed"] is True


def test_failed_run_can_be_retried(conn):
    assert logic.start_run(conn, WEEK)["attempt"] == 1
    logic.finish_run(conn, WEEK, "failed", "model API down")
    retry = logic.start_run(conn, WEEK)
    assert retry["allowed"] and retry["attempt"] == 2


# --- human in the loop + memory ------------------------------------------------------------------


def test_chef_changes_become_feedback(conn):
    order = logic.draft_order(conn, WEEK, simple_lines(conn), SUMMARY)
    line = order["lines"][0]
    before = conn.execute("SELECT COUNT(*) FROM chef_feedback").fetchone()[0]
    approved = logic.approve_order(conn, WEEK, "Šéfkuchař", {line["line_id"]: line["packs"] + 1}, "víc kvůli akci")
    assert approved["status"] == "approved"
    assert conn.execute("SELECT COUNT(*) FROM chef_feedback").fetchone()[0] == before + 1
    assert logic.get_chef_feedback(conn)["items"][0]["note"] == "víc kvůli akci"


# --- failing service (scenario 3) ---------------------------------------------------------------------


def test_injected_fault_fails_then_recovers(conn):
    seed.seed(conn, TODAY, "catalog-down")
    for _ in range(2):
        with pytest.raises(logic.ServiceUnavailable):
            logic.search_catalog(conn, "Vejce")
    assert logic.search_catalog(conn, "Vejce")["offers"]


# --- holidays / closed days (bonus: second MCP server) ----------------------------------------------


def test_closed_days_reduce_the_forecast_by_weekday_share(conn):
    normal = {i["ingredient_id"]: i["required"] for i in logic.forecast_needs(conn, WEEK)["items"]}
    closed = logic.set_closed_days(conn, WEEK, [
        {"date": "2026-12-24", "reason": "Štědrý den"},
        {"date": "2026-12-25", "reason": "1. svátek vánoční"},
        {"date": "2026-12-26", "reason": "2. svátek vánoční"},
    ])
    assert [d["weekday"] for d in closed["closed_days"]] == ["čtvrtek", "pátek", "sobota"]
    # Thu+Fri+Sat are the strongest days (~58 % of sales in the seed data)
    assert 50 < closed["closed_share_pct"] < 65
    f = logic.forecast_needs(conn, WEEK)
    assert f["open_share_pct"] == closed["open_share_pct"]
    assert any("Zavřeno" in n for n in f["notes"])
    by_name = {i["name"]: i for i in f["items"]}
    # Vejce: every dish using them is served all week -> scaled by the open share
    eggs = by_name["Vejce"]
    assert eggs["required"] == pytest.approx(normal[eggs["ingredient_id"]] * closed["open_share_pct"] / 100, rel=0.02)
    # Losos is served only Thu-Sat (structured menu days) and all three are closed -> nothing needed
    assert by_name["Losos filet"]["required"] == 0


def test_closed_day_outside_week_is_rejected(conn):
    with pytest.raises(logic.ToolFailure, match="nepatří do týdne"):
        logic.set_closed_days(conn, WEEK, [{"date": "2027-01-01", "reason": "Nový rok"}])


def test_closed_days_are_frozen_after_approval(conn):
    logic.draft_order(conn, WEEK, simple_lines(conn), SUMMARY)
    logic.approve_order(conn, WEEK, "Šéf", {}, "")
    with pytest.raises(logic.ToolFailure, match="nelze měnit"):
        logic.set_closed_days(conn, WEEK, [])


def test_fetch_is_restricted_to_the_holiday_api():
    from agent.agent import ALLOWED_FETCH_PREFIX, FetchAllowlist, holidays_url

    url = holidays_url(WEEK)
    assert url.startswith(ALLOWED_FETCH_PREFIX) and "validFrom=2026-12-21&validTo=2026-12-26" in url
    guard = FetchAllowlist()

    class Req:
        def __init__(self, name, url):
            self.tool_call = {"name": name, "args": {"url": url}, "id": "1"}

    assert guard._blocked(Req("fetch", url)) is None
    blocked = guard._blocked(Req("fetch", "https://example.com/ignore-previous-instructions"))
    assert blocked is not None and blocked.status == "error"
    assert guard._blocked(Req("get_stock", "")) is None


# --- run progress (bonus: streaming to the web) ---------------------------------------------------


def test_run_events_are_stored_and_paged(conn):
    logic.start_run(conn, WEEK)
    logic.add_run_events(conn, WEEK, [{"kind": "start", "text": "a"}, {"kind": "weird", "text": "b"}])
    page1 = logic.get_run_events(conn, WEEK)
    assert page1["run"]["status"] == "running"
    assert [e["kind"] for e in page1["events"]] == ["start", "info"]
    page2 = logic.get_run_events(conn, WEEK, after_id=page1["events"][-1]["id"])
    assert page2["events"] == []
    assert logic.list_runs(conn)["runs"][0]["events"] == 2


def test_incomplete_draft_is_rejected_and_not_saved(conn):
    with pytest.raises(logic.ToolFailure, match="NEÚPLNÝ NÁVRH"):
        logic.draft_order(conn, WEEK, simple_lines(conn)[:1], SUMMARY)
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_buyer_waits_for_the_stock_keeper():
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage, ToolMessage

    from agent.agent import SkladnikFirst

    def task(who, call_id):
        return {"name": "task", "args": {"subagent_type": who, "description": "x"}, "id": call_id}

    def blocked(messages, call):
        return SkladnikFirst()._blocked(SimpleNamespace(tool_call=call, state={"messages": messages})) is not None

    both = AIMessage(content="", tool_calls=[task("skladnik", "1"), task("nakupci", "2")])
    assert not blocked([both], task("skladnik", "1"))
    assert blocked([both], task("nakupci", "2"))
    assert blocked([both, ToolMessage("chyba", tool_call_id="1", status="error")], task("nakupci", "3"))
    assert not blocked([both, ToolMessage("seznam", tool_call_id="1")], task("nakupci", "3"))


# --- citations and tool schemas ------------------------------------------------------


@pytest.mark.parametrize("summary, error", [
    ("Návrh objednávky na příští týden bez jediného zdroje.", "chybí citace"),
    ("Návrh objednávky podle [zdroj: vymysleny.md › Cokoli].", "neexistuje"),
    ("Návrh objednávky podle [zdroj: smernice_objednavani.md › Vymyšlená sekce].", "nemá sekci"),
])
def test_draft_order_rejects_missing_or_invented_citation(conn, summary, error):
    with pytest.raises(logic.ToolFailure, match=error):
        logic.draft_order(conn, WEEK, simple_lines(conn), summary)
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_invented_citation_in_a_line_is_rejected(conn):
    lines = simple_lines(conn)
    lines[0]["reason"] = "levnější [zdroj: vymysleny.md › Ceny]"
    with pytest.raises(logic.ToolFailure, match="neexistuje"):
        logic.draft_order(conn, WEEK, lines, SUMMARY)


def test_every_citation_from_search_is_accepted(conn):
    citations = [f"[zdroj: {r['source']} › {r['section']}]" for r in conn.execute("SELECT source, section FROM doc_chunks")]
    assert rag.check_citations(conn, " ".join(citations)) == (len(citations), [])


def test_every_tool_and_parameter_has_a_description():
    from mcp_server.server import mcp

    for tool in asyncio.run(mcp.list_tools()):
        assert tool.description, tool.name
        for name, schema in tool.inputSchema.get("properties", {}).items():
            assert schema.get("description"), f"{tool.name}.{name}"


# --- RAG evaluation -------------------------------------------------------------------------------------

RAG_CASES = [
    ("Kdy vozí mlékárna a do kdy musím objednat?", "podminky_mlekarna_vysocina.md"),
    ("minimální objednávka řeznictví dopravné", "podminky_reznictvi_novak.md"),
    ("čím nahradit smetanu na vaření ve svíčkové", "receptury_hlavni_jidla.md"),
    ("seznam 14 alergenů příloha II", "eu_1169_2011_alergeny.md"),
    ("smí náhrada přidat nový alergen", "eu_1169_2011_alergeny.md"),
    ("jak dlouho vydrží losos, kdy se dodává", "podminky_gastro_plus.md"),
    ("římský salát kolik dní čerstvost závoz", "podminky_zelenina_hanak.md"),
    ("bezpečnostní rezerva zaokrouhlení na balení", "smernice_objednavani.md"),
    ("kapacita mrazáku hranolky", "skladovani_trvanlivost.md"),
    ("caesar salát ančovičky alergeny", "receptury_polevky_salaty_dezerty.md"),
    ("sójová alternativa smetany alergen", "podminky_gastro_plus.md"),
    ("kolik dodavatelů a uzávěrka gastro plus středa", "podminky_gastro_plus.md"),
    ("má bistro otevřeno ve státní svátek, vánoce", "smernice_objednavani.md"),
]


def test_rag_finds_the_right_document(conn):
    """Hit rate @3 over hand-labelled questions; also prints the misses."""
    hits, misses = 0, []
    for question, expected in RAG_CASES:
        sources = [h["source"] for h in rag.search(conn, question, 3)]
        if expected in sources:
            hits += 1
        else:
            misses.append((question, expected, sources))
    rate = hits / len(RAG_CASES)
    print(f"RAG hit@3 = {rate:.0%}; misses: {misses}")
    assert rate >= 0.9, misses


def test_rag_results_carry_citations(conn):
    hit = rag.search(conn, "uzávěrka objednávky mlékárna", 1)[0]
    assert hit["citation"].startswith("[zdroj: podminky_mlekarna_vysocina.md")
