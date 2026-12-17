"""Approval UI for the chef - the human in the loop.

On Monday morning the chef opens the draft the Sunday run prepared, can change
pack counts, and approves (the order is then sent to suppliers) or rejects it.
The web app has no database and no model: it is a plain MCP client of the
restaurant server, so all rules (one order per week, idempotent sending)
are enforced in one place.

    uv run uvicorn web.app:app --port 8080
"""

from __future__ import annotations

import html
import json
import os
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8050/mcp")

app = FastAPI(title="Bistro U Lípy - schválení objednávky")


class McpError(Exception):
    pass


@asynccontextmanager
async def mcp_session():
    async with streamablehttp_client(MCP_URL) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def call(tool: str, **args) -> dict:
    try:
        async with mcp_session() as s:
            result = await s.call_tool(tool, args)
    except Exception as e:  # noqa: BLE001 - server down shows as a message, not a 500
        raise McpError(f"MCP server nedostupný ({MCP_URL}): {type(e).__name__}") from e
    if result.isError:
        raise McpError(result.content[0].text if result.content else "chyba nástroje")
    if result.structuredContent is not None:
        return result.structuredContent.get("result", result.structuredContent)
    return json.loads(result.content[0].text)


e = html.escape


def czk(value: float | None) -> str:
    return f"{(value or 0):,.0f} Kč".replace(",", "\u00a0")

STYLE = """
body{font-family:system-ui,sans-serif;margin:2rem auto;max-width:1100px;padding:0 1rem;color:#222}
h1{font-size:1.5rem} table{border-collapse:collapse;width:100%;margin:1rem 0}
th,td{border-bottom:1px solid #ddd;padding:.4rem;text-align:left;vertical-align:top;font-size:.9rem}
th{background:#f4f4f4} .num{text-align:right} input[type=number]{width:4.5rem}
.st{padding:.1rem .5rem;border-radius:.6rem;font-size:.8rem;background:#eee}
.draft{background:#fff3cd}.approved{background:#cfe2ff}.sent{background:#d1e7dd}.rejected{background:#f8d7da}
.warn{background:#fff3cd;padding:.5rem 1rem;border-left:4px solid #e0a800}
.err{background:#f8d7da;padding:.5rem 1rem;border-left:4px solid #b02a37}
.ok{background:#d1e7dd;padding:.5rem 1rem;border-left:4px solid #146c43}
.summary{white-space:pre-wrap;background:#f8f9fa;padding:1rem;border-radius:.4rem}
.sub{color:#b35c00;font-weight:600} button{padding:.4rem 1rem;margin-right:.5rem;cursor:pointer}
form.inline{display:inline}
"""


def page(title: str, body: str, msg: str = "", kind: str = "ok") -> HTMLResponse:
    note = f'<p class="{kind}">{e(msg)}</p>' if msg else ""
    return HTMLResponse(
        f"<!doctype html><html lang='cs'><head><meta charset='utf-8'><title>{e(title)}</title>"
        f"<style>{STYLE}</style></head><body><p><a href='/'>← Objednávky</a></p>{note}{body}</body></html>"
    )


def status_badge(status: str) -> str:
    labels = {"draft": "čeká na schválení", "approved": "schváleno", "sent": "odesláno", "rejected": "zamítnuto"}
    return f'<span class="st {e(status)}">{e(labels.get(status, status))}</span>'


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def index(msg: str = "", kind: str = "ok"):
    try:
        orders = (await call("list_orders"))["orders"]
    except McpError as err:
        return page("Objednávky", "<h1>Objednávky surovin</h1>", str(err), "err")
    rows = "".join(
        f"<tr><td><a href='/orders/{e(o['week'])}'>{e(o['week'])}</a></td><td>{status_badge(o['status'])}</td>"
        f"<td class='num'>{czk(o['total_czk'])}</td><td>{e(o['updated_at'] or '')}</td>"
        f"<td>{e(o['approved_by'] or '')}</td><td>{e(o['sent_at'] or '')}</td></tr>"
        for o in orders
    ) or "<tr><td colspan=6>Zatím žádný návrh. Návrh vytváří týdenní běh agenta (CronJob, neděle 20:00).</td></tr>"
    body = ("<h1>Bistro U Lípy - týdenní objednávky surovin</h1><table><tr><th>Týden</th><th>Stav</th>"
            "<th class='num'>Celkem bez DPH</th><th>Změněno</th><th>Schválil</th><th>Odesláno</th></tr>"
            f"{rows}</table>")
    return page("Objednávky", body, msg, kind)


@app.get("/orders/{week}", response_class=HTMLResponse)
async def order_detail(week: str, msg: str = "", kind: str = "ok"):
    try:
        o = await call("get_order", week=week)
    except McpError as err:
        return page(week, f"<h1>Objednávka {e(week)}</h1>", str(err), "err")
    editable = o["status"] == "draft"
    warnings = "".join(f"<li>{e(w)}</li>" for w in o["warnings"])
    rows = []
    for l in o["lines"]:
        packs = (f"<input type='number' min='0' max='200' name='packs_{l['line_id']}' value='{l['packs']}'>"
                 if editable else str(l["packs"]))
        changed = "" if l["packs"] == l["proposed_packs"] else f"<br><small>agent navrhl {l['proposed_packs']}</small>"
        sub = f"<div class='sub'>náhrada za: {e(l['substitute_for'])}</div>" if l["substitute_for"] else ""
        rows.append(
            f"<tr><td>{e(l['supplier'])}</td><td>{e(l['product_name'])}{sub}<small>{e(l['allergens'])}</small></td>"
            f"<td class='num'>{packs}{changed}</td><td class='num'>{l['quantity']:g} {e(l['unit'])}</td>"
            f"<td class='num'>{czk(l['line_total_czk'])}</td><td><small>{e(l['reason'])}</small></td></tr>")
    suppliers = "".join(f"<li>{e(s['supplier'])}: {czk(s['total_czk'])}</li>" for s in o["suppliers"])
    table = ("<table><tr><th>Dodavatel</th><th>Položka</th><th class='num'>Balení</th><th class='num'>Množství</th>"
             f"<th class='num'>Cena</th><th>Zdůvodnění agenta</th></tr>{''.join(rows)}</table>")
    body = [f"<h1>Objednávka na týden {e(week)} {status_badge(o['status'])}</h1>",
            f"<p><b>Celkem bez DPH: {czk(o['total_czk'])}</b></p><ul>{suppliers}</ul>",
            f"<div class='warn'><b>Varování kontroly:</b><ul>{warnings}</ul></div>" if warnings else "",
            f"<h2>Shrnutí agenta</h2><div class='summary'>{e(o['summary'])}</div>"]
    if editable:
        body.append(
            f"<h2>Řádky (upravte počet balení, 0 = odebrat)</h2><form method='post' action='/orders/{e(week)}/approve'>"
            f"{table}<p>Schvaluje: <input name='chef' required placeholder='jméno'> Poznámka: "
            "<input name='note' size='50' placeholder='proč jste upravili množství (agent se z toho učí)'></p>"
            "<button type='submit'>Schválit a odeslat dodavatelům</button></form>"
            f"<form method='post' action='/orders/{e(week)}/reject'><p>Zamítnout - důvod: "
            "<input name='note' size='50' required> <input name='chef' required placeholder='jméno'> "
            "<button type='submit'>Zamítnout</button></p></form>")
    else:
        body.append(f"<h2>Řádky</h2>{table}")
        if o["status"] == "approved":
            body.append(f"<form method='post' action='/orders/{e(week)}/send'><button>Odeslat dodavatelům</button></form>")
        if o.get("chef_note"):
            body.append(f"<p>Poznámka šéfkuchaře ({e(o['approved_by'] or '')}): {e(o['chef_note'])}</p>")
    return page(f"Objednávka {week}", "".join(body), msg, kind)


def back(week: str, msg: str, kind: str = "ok") -> RedirectResponse:
    return RedirectResponse(f"/orders/{quote(week)}?msg={quote(msg)}&kind={kind}", status_code=303)


@app.post("/orders/{week}/approve")
async def approve(week: str, request: Request):
    form = await request.form()
    packs = {k.removeprefix("packs_"): int(v) for k, v in form.items() if k.startswith("packs_") and str(v).strip()}
    try:
        current = {str(l["line_id"]): l["packs"] for l in (await call("get_order", week=week))["lines"]}
        changed = {k: v for k, v in packs.items() if current.get(k) != v}
        await call("approve_order", week=week, chef=str(form.get("chef", "")), packs=changed, note=str(form.get("note", "")))
    except McpError as err:
        return back(week, f"Schválení selhalo: {err}", "err")
    return await send(week)


@app.post("/orders/{week}/send")
async def send(week: str):
    try:
        result = await call("send_order", week=week)
    except McpError as err:
        return back(week, f"Schváleno, ale odeslání selhalo - zkuste 'Odeslat' znovu: {err}", "err")
    if result["already_sent"]:
        return back(week, "Objednávka už byla odeslána dříve - nic se neodeslalo podruhé.")
    to = ", ".join(m["supplier"] for m in result["emails"])
    return back(week, f"Schváleno a odesláno: {to}.")


@app.post("/orders/{week}/reject")
async def reject(week: str, request: Request):
    form = await request.form()
    try:
        await call("reject_order", week=week, chef=str(form.get("chef", "")), note=str(form.get("note", "")))
    except McpError as err:
        return back(week, f"Zamítnutí selhalo: {err}", "err")
    return back(week, "Návrh zamítnut. Nový návrh vytvoří další běh agenta.")
