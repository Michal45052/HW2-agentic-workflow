"""MCP server "restaurant" - the only owner of the restaurant database.

Tools (grouped by who may call them - the agent loads only AGENT_TOOLS):

  agent, read     get_menu, get_sales, get_stock, forecast_needs, search_catalog,
                  check_substitute, search_documents, get_chef_feedback, get_order
  agent, write    set_closed_days        (holidays found via the second MCP server "fetch")
                  draft_order            (saves THE draft of the week, never sends)
  workflow code   start_run, finish_run, add_run_events  (weekly_run.py)
  human (web UI)  list_orders, list_runs, get_run_events, approve_order, reject_order, send_order
  test scenarios  inject_fault

Run:  uv run python -m mcp_server.server        # http://127.0.0.1:8050/mcp
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_server import db, logic, rag

HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("MCP_PORT", "8050"))

mcp = FastMCP(
    "restaurant",
    instructions="Data a pravidla pro týdenní objednávku surovin restaurace Bistro U Lípy.",
    host=HOST,
    port=PORT,
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
SEND = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)


# The description lands in the tool's input schema, so the model sees it next to the parameter.
Week = Annotated[str, Field(description="ISO týden ve formátu RRRR-Www, např. 2026-W52")]
Chef = Annotated[str, Field(description="jméno šéfkuchaře, který rozhodl")]


@contextmanager
def tool_call():
    """One connection per call; turn domain errors into MCP tool errors (isError=true)."""
    conn = db.connect()
    try:
        yield conn
    except (logic.ToolFailure, ValueError) as e:
        raise ToolError(str(e)) from e
    finally:
        conn.close()


# --- agent: read -------------------------------------------------------------


@mcp.tool(annotations=READ)
def get_menu(week: Week) -> dict[str, Any]:
    """Menu na zadaný týden: jídla, jejich receptury (surovina, množství na porci) a alergeny jídla."""
    with tool_call() as conn:
        return logic.get_menu(conn, week)


@mcp.tool(annotations=READ)
def get_sales(
    weeks: Annotated[int, Field(description="kolik posledních týdnů zahrnout (výchozí 4)")] = 4,
) -> dict[str, Any]:
    """Prodeje jídel (porce) za posledních N týdnů: porce po týdnech, průměr na týden, podíl pátku a soboty."""
    with tool_call() as conn:
        return logic.get_sales(conn, weeks)


@mcp.tool(annotations=READ)
def get_stock() -> dict[str, Any]:
    """Aktuální stav skladu všech surovin (množství v jednotce suroviny: kg, l, ks)."""
    with tool_call() as conn:
        return logic.get_stock(conn)


@mcp.tool(annotations=READ)
def forecast_needs(
    week: Week,
    safety_pct: Annotated[float, Field(description="bezpečnostní rezerva v % (0-50, výchozí 10 podle interní směrnice)")] = 10,
    new_dish_portions: Annotated[int, Field(description="odhad porcí na týden pro jídla bez historie prodejů")] = 50,
) -> dict[str, Any]:
    """Vypočítá potřebu surovin na týden: průměr prodaných porcí × podíl otevřených dnů × receptura × (1 + rezerva) − sklad.

    Zavírací dny týdne (set_closed_days) kód odečte podle toho, kolik se v daný den v týdnu obvykle prodá.

    Počítá kód, ne model - výsledek `to_order` je výchozí bod návrhu. Model ho může upravit
    (opravy šéfkuchaře, trvanlivost, balení), ale musí to zdůvodnit.
    """
    with tool_call() as conn:
        return logic.forecast_needs(conn, week, safety_pct, new_dish_portions)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
def search_catalog(
    ingredient: Annotated[str, Field(description="název suroviny (stačí část, např. smetana) nebo její id")],
) -> dict[str, Any]:
    """Nabídky dodavatelů pro surovinu: catalog_id, balení, cena za balení i za jednotku, dostupnost,
    minimální objednávka a dny závozu dodavatele. Řazeno: dostupné a nejlevnější první.

    Katalog je externí služba dodavatelů - může být dočasně nedostupná (pak zkus znovu).
    """
    with tool_call() as conn:
        return logic.search_catalog(conn, ingredient)


@mcp.tool(annotations=READ)
def check_substitute(
    original: Annotated[str, Field(description="původní surovina z receptury: název nebo id")],
    substitute: Annotated[str, Field(description="navrhovaná náhrada: název nebo id")],
    week: Week,
) -> dict[str, Any]:
    """Ověří pravidlo alergenů: smí `substitute` nahradit `original` ve všech jídlech týdne?

    allowed=false znamená, že náhrada by do některého jídla přidala nový alergen - je zakázaná.
    """
    with tool_call() as conn:
        return logic.check_substitute(conn, original, substitute, week)


@mcp.tool(annotations=READ)
def search_documents(
    query: Annotated[str, Field(description="dotaz česky, klíčová slova, např. mlékárna dny závozu uzávěrka")],
    k: Annotated[int, Field(description="kolik úryvků vrátit (1-8, výchozí 4)")] = 4,
) -> dict[str, Any]:
    """Vyhledá v dokumentech restaurace (RAG): obchodní podmínky dodavatelů (minimální objednávka,
    dny a uzávěrky závozu), receptury a povolené náhrady, pravidla o alergenech (EU 1169/2011),
    interní směrnice objednávání a skladování.

    Vrací úryvky s polem `citation` - tu uveď u každého tvrzení, které z dokumentu použiješ.
    """
    with tool_call() as conn:
        k = max(1, min(int(k), 8))
        hits = rag.search(conn, query, k)
        return {"query": query, "hits": hits, "found": len(hits)}


@mcp.tool(annotations=READ)
def get_chef_feedback(
    limit: Annotated[int, Field(description="kolik posledních oprav vrátit (výchozí 20)")] = 20,
) -> dict[str, Any]:
    """Dlouhodobá paměť: opravy, které šéfkuchař udělal v minulých návrzích (navrženo vs. schváleno + poznámka)."""
    with tool_call() as conn:
        return logic.get_chef_feedback(conn, limit)


@mcp.tool(annotations=READ)
def get_order(week: Week) -> dict[str, Any]:
    """Objednávka týdne: stav (draft/approved/sent/rejected), řádky, součty podle dodavatelů, varování."""
    with tool_call() as conn:
        return logic.get_order(conn, week)


# --- agent: write --------------------------------------------------------------


class ClosedDay(BaseModel):
    """Den, kdy má bistro zavřeno."""

    date: str = Field(description="datum YYYY-MM-DD uvnitř objednávaného týdne")
    reason: str = Field(description="důvod, např. název státního svátku")


@mcp.tool(annotations=WRITE)
def set_closed_days(
    week: Week,
    days: Annotated[list[ClosedDay], Field(description="zavřené dny týdne; prázdný seznam = otevřeno celý týden")],
) -> dict[str, Any]:
    """Uloží dny, kdy má bistro v týdnu zavřeno (státní svátky podle směrnice). Prázdný seznam = otevřeno celý týden.

    Volej PŘED forecast_needs: výpočet potřeby pak odečte prodej zavřených dnů.
    Přepíše dříve uložené zavírací dny týdne. Vrací podíl zavřených dnů na týdenním prodeji.
    """
    with tool_call() as conn:
        return logic.set_closed_days(conn, week, [d.model_dump() for d in days])


class OrderLine(BaseModel):
    """Jeden řádek návrhu objednávky."""

    catalog_id: int = Field(description="catalog_id nabídky ze search_catalog")
    packs: int = Field(ge=1, le=200, description="počet balení (celé číslo)")
    reason: str = Field(description="krátké zdůvodnění množství a dodavatele, s citací zdroje, pokud nějaký použiješ")
    substitute_for: str | None = Field(
        default=None,
        description="vyplň JEN u náhrady: název nebo id původní suroviny, kterou tato položka nahrazuje",
    )


@mcp.tool(annotations=WRITE)
def draft_order(
    week: Week,
    lines: Annotated[list[OrderLine], Field(description="řádky objednávky, každá katalogová položka nejvýš jednou")],
    summary: Annotated[str, Field(description="zdůvodnění celého návrhu pro šéfkuchaře (česky), alespoň s jednou citací [zdroj: soubor.md › sekce]")],
) -> dict[str, Any]:
    """Uloží návrh objednávky na týden (stav 'draft', čeká na schválení šéfkuchařem). NIC NEODESÍLÁ.

    Kód zkontroluje každý řádek (existence a dostupnost položky, pravidlo alergenů u náhrad),
    spočítá množství a ceny a vrátí varování (nepokrytá potřeba, minimální objednávka dodavatele).
    Návrh, kterému chybí víc než pětina potřebných surovin, odmítne - pošli vždy všechny řádky najednou.
    Opakované volání návrh týdne přepíše - na týden existuje vždy jen jedna objednávka.
    Pokud je objednávka týdne už schválená nebo odeslaná, nástroj skončí chybou (pravidlo 1 objednávka/týden).

    Citace [zdroj: soubor.md › sekce] opisuj přesně z pole `citation` nástroje search_documents. Kód ověří,
    že summary má alespoň jednu citaci a že každý citovaný dokument i sekce existují, jinak návrh odmítne.
    """
    with tool_call() as conn:
        return logic.draft_order(conn, week, [l.model_dump() for l in lines], summary)


# --- workflow code (weekly_run.py) -----------------------------------------------


@mcp.tool(annotations=WRITE)
def start_run(
    week: Week,
    force: Annotated[bool, Field(description="true = přepracovat návrh, který čeká na schválení")] = False,
) -> dict[str, Any]:
    """[workflow] Zaeviduje start týdenního běhu. allowed=false = běh se nesmí provést (už objednáno / čeká na schválení)."""
    with tool_call() as conn:
        return logic.start_run(conn, week, force)


@mcp.tool(annotations=WRITE)
def finish_run(
    week: Week,
    status: Annotated[str, Field(description="výsledek běhu: done nebo failed")],
    message: Annotated[str, Field(description="krátký popis výsledku nebo chyby")] = "",
) -> dict[str, Any]:
    """[workflow] Zaeviduje konec týdenního běhu (status 'done' nebo 'failed')."""
    with tool_call() as conn:
        return logic.finish_run(conn, week, status, message)


class RunEvent(BaseModel):
    kind: str = Field(description="start/plan/tool/subagent/result/error/info/end")
    text: str = Field(description="text události (nejvýš 1000 znaků)")
    ts: str | None = Field(default=None, description="čas události ISO 8601; prázdné = teď")


@mcp.tool(annotations=WRITE)
def add_run_events(
    week: Week,
    events: Annotated[list[RunEvent], Field(description="nové události v pořadí, jak nastaly (nejvýš 200)")],
) -> dict[str, Any]:
    """[workflow] Přidá záznamy o průběhu běhu agenta (zobrazuje je web šéfkuchaři)."""
    with tool_call() as conn:
        return logic.add_run_events(conn, week, [e.model_dump() for e in events])


# --- human (web UI) ------------------------------------------------------------------


@mcp.tool(annotations=READ)
def list_runs() -> dict[str, Any]:
    """[web] Přehled týdenních běhů agenta (stav, počet pokusů, počet událostí)."""
    with tool_call() as conn:
        return logic.list_runs(conn)


@mcp.tool(annotations=READ)
def get_run_events(
    week: Week,
    after_id: Annotated[int, Field(description="vrátit jen události s vyšším id; 0 = všechny")] = 0,
) -> dict[str, Any]:
    """[web] Průběh běhu agenta pro týden: stav běhu a události s id > after_id."""
    with tool_call() as conn:
        return logic.get_run_events(conn, week, after_id)


@mcp.tool(annotations=READ)
def list_orders() -> dict[str, Any]:
    """[šéfkuchař] Přehled objednávek všech týdnů."""
    with tool_call() as conn:
        return logic.list_orders(conn)


@mcp.tool(annotations=WRITE)
def approve_order(
    week: Week,
    chef: Chef,
    packs: Annotated[dict[str, int] | None, Field(description="úpravy: id řádku -> nový počet balení (0 = smazat řádek)")] = None,
    note: Annotated[str, Field(description="poznámka k úpravám, uloží se do paměti agenta")] = "",
) -> dict[str, Any]:
    """[šéfkuchař] Schválí návrh. packs = {line_id: nový počet balení} pro upravené řádky (0 = smazat řádek).
    Úpravy se uloží jako zpětná vazba do dlouhodobé paměti agenta."""
    with tool_call() as conn:
        return logic.approve_order(conn, week, chef, {int(k): v for k, v in (packs or {}).items()}, note)


@mcp.tool(annotations=WRITE)
def reject_order(
    week: Week,
    chef: Chef,
    note: Annotated[str, Field(description="důvod zamítnutí")],
) -> dict[str, Any]:
    """[šéfkuchař] Zamítne návrh s důvodem. Nový návrh vytvoří další běh agenta."""
    with tool_call() as conn:
        return logic.reject_order(conn, week, chef, note)


@mcp.tool(annotations=SEND)
def send_order(week: Week) -> dict[str, Any]:
    """[šéfkuchař] Odešle SCHVÁLENOU objednávku dodavatelům (e-mail do outboxu). Opakované volání nic znovu neodešle."""
    with tool_call() as conn:
        return logic.send_order(conn, week)


# --- test scenarios ----------------------------------------------------------------------


@mcp.tool(annotations=WRITE)
def inject_fault(
    tool: Annotated[str, Field(description="název nástroje, který má selhat")],
    times: Annotated[int, Field(description="kolik příštích volání selže")] = 1,
    message: Annotated[str, Field(description="text chyby")] = "Služba je dočasně nedostupná (HTTP 503).",
) -> dict[str, Any]:
    """[test] Nastaví, že příštích `times` volání nástroje `tool` skončí chybou (testovací scénář 3)."""
    with tool_call() as conn:
        return logic.inject_fault(conn, tool, times, message)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    with db.connect() as conn:
        ingredients = conn.execute("SELECT COUNT(*) FROM ingredients").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM doc_chunks").fetchone()[0]
    return JSONResponse({"ok": True, "ingredients": ingredients, "doc_chunks": chunks})


def prepare_database() -> None:
    """On start: seed only an EMPTY database (state survives pod restarts), always rebuild the RAG index."""
    from datetime import date

    from mcp_server import seed

    with db.connect() as conn:
        empty = conn.execute("SELECT COUNT(*) FROM ingredients").fetchone()[0] == 0
        if empty and os.environ.get("SEED_IF_EMPTY", "1") == "1":
            info = seed.seed(conn, date.today())
            print(f"empty database seeded: {info}")
        chunks = rag.build_index(conn)
        print(f"RAG index: {chunks} chunks from {rag.DOCS_DIR}")


if __name__ == "__main__":
    prepare_database()
    print(f"restaurant MCP server on http://{HOST}:{PORT}/mcp  (db: {db.DB_PATH})")
    mcp.run(transport="streamable-http")
