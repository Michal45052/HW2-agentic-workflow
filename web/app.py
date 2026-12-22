"""Approval UI for the chef - the human in the loop.

On Monday morning the chef opens the draft the Sunday run prepared, can change
pack counts, and approves (the order is then sent to suppliers) or rejects it.
/runs/{week} shows the progress of the agent run live (polling get_run_events).
The web app has no database and no model: it is a plain MCP client of the
restaurant server, so all rules (one order per week, idempotent sending)
are enforced in one place.

    uv run uvicorn web.app:app --port 8080
"""

from __future__ import annotations

import html
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import date
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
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


def cz_date(iso: str | None) -> str:
    """'2027-01-01' -> '1. 1. 2027', '2026-12-23T00:21:38' -> '23. 12. 2026 0:21'."""
    if not iso:
        return ""
    y, m, d = iso[:10].split("-")
    time = f" {int(iso[11:13])}:{iso[14:16]}" if len(iso) >= 16 else ""
    return f"{int(d)}. {int(m)}. {y}{time}"


def week_range(week: str) -> str:
    """'2026-W53' -> '28. 12. – 2. 1. 2027' (Mon-Sat, the bistro is closed on Sunday)."""
    try:
        y, w = week.split("-W")
        mon, sat = date.fromisocalendar(int(y), int(w), 1), date.fromisocalendar(int(y), int(w), 6)
    except ValueError:
        return ""
    return f"{mon.day}. {mon.month}. – {sat.day}. {sat.month}. {sat.year}"


def rich(text: str) -> str:
    """Escape the agent's text and set its citations apart from the prose."""
    return re.sub(r"\[zdroj:\s*([^\]]+)\]", r"<cite>zdroj: \1</cite>", e(text))


def split_outside(text: str, sep: str) -> list[str]:
    """Split on `sep`, but not inside parentheses."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        depth = max(0, depth + (ch == "(") - (ch == ")"))
        if ch == sep and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    return [x.strip() for x in [*parts, text[start:]] if x.strip()]


def summary_html(text: str) -> str:
    """The agent writes one block of text. Show it as topic rows ("Dodavatelé: a; b" -> a heading
    with a list) and move citations to numbered sources below. Only the layout changes, no text is dropped."""
    sources: list[str] = []

    def footnotes(match: re.Match) -> str:
        for ref in re.findall(r"\[zdroj:\s*([^\]]+)\]", match[0]):
            if ref.strip() not in sources:
                sources.append(ref.strip())
        return "".join(f"\x01{sources.index(r.strip()) + 1}\x02" for r in re.findall(r"\[zdroj:\s*([^\]]+)\]", match[0]))

    def show(part: str) -> str:
        return re.sub("\x01(\\d+)\x02", lambda m: f"<sup><a href='#zdroj-{m[1]}' title='{e(sources[int(m[1]) - 1])}'>[{m[1]}]</a></sup>",
                      e(part[:1].upper() + part[1:]))

    text = re.sub(r"\s*\[zdroj:[^\]]+\](?:[\s,;]*\[zdroj:[^\]]+\])*", footnotes, text)
    sentences = re.split("\\n+|(?<=[\\w)%\x02]\\.)(?<!\\b\\w\\.)(?<!\\d\\.)\\s+(?=[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ])", text)
    intro, rows = [], []
    for sentence in filter(None, (x.strip() for x in sentences)):
        topic = re.match(r"([A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^:;.(\d]{2,40}):\s+(.+)", sentence, flags=re.DOTALL)
        if not topic:
            intro.append(show(sentence))
            continue
        items = split_outside(topic[2], ";")
        if len(items) == 1:  # "Gastro Plus (...), Novák (...), ..." is a list as well
            by_comma = split_outside(topic[2], ",")
            if len(by_comma) > 2 and all("(" in x for x in by_comma):
                items = by_comma
        content = show(items[0]) if len(items) == 1 else "<ul>" + "".join(f"<li>{show(x)}</li>" for x in items) + "</ul>"
        attention = " class='attention'" if re.match(r"Otevřen|Pozor|Problém|Upozorn", topic[1]) else ""
        rows.append(f"<div{attention}><dt>{e(topic[1])}</dt><dd>{content}</dd></div>")
    refs = "".join(f"<li id='zdroj-{n}'>{e(x)}</li>" for n, x in enumerate(sources, start=1))
    return ((f"<p>{' '.join(intro)}</p>" if intro else "") + (f"<dl>{''.join(rows)}</dl>" if rows else "")
            + (f"<div class='sources'><b>Zdroje</b><ol>{refs}</ol></div>" if refs else ""))


STYLE = """
:root{--ink:#1d2a24;--muted:#5d6b64;--line:#dfe5e1;--bg:#f3f6f4;--card:#fff;--brand:#23573f;--brand-dark:#183f2d}
*{box-sizing:border-box} body{font:16px/1.5 system-ui,sans-serif;margin:0;background:var(--bg);color:var(--ink)}
header{background:var(--brand);color:#fff} header div,main{max-width:1120px;margin:0 auto;padding:0 1.25rem}
header div{display:flex;align-items:baseline;gap:1rem;padding-block:.9rem;flex-wrap:wrap}
header a{color:#fff;text-decoration:none;font-size:1.2rem;font-weight:700} header span{color:#cfe0d6;font-size:.9rem}
main{padding-block:1.5rem 3rem} a{color:var(--brand)}
h1{font-size:1.6rem;line-height:1.25;margin:.5rem 0 .25rem;display:flex;gap:.75rem;align-items:center;flex-wrap:wrap}
h2{font-size:1.15rem;margin:2rem 0 .75rem} .lead{color:var(--muted);margin:0 0 1.25rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow-x:auto} .pad{padding:1rem 1.25rem}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:.75rem;margin:1.25rem 0}
.stats .card{padding:.85rem 1.1rem} .stats span{display:block;color:var(--muted);font-size:.85rem}
.stats b{font-size:1.35rem;font-variant-numeric:tabular-nums} .stats small{display:block;color:var(--muted)}
table{border-collapse:collapse;width:100%;font-size:.93rem} th,td{padding:.6rem .8rem;text-align:left;vertical-align:top;border-top:1px solid var(--line)}
thead th{border-top:0;color:var(--muted);font-size:.82rem;font-weight:600} .num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
tr.group th{background:#e9f0ec;font-size:.95rem} td.why{color:var(--muted);font-size:.86rem;max-width:26rem} td.item{min-width:13rem}
.tag{display:inline-block;background:#fbeed3;color:#6d4700;border-radius:4px;padding:0 .4rem;font-size:.75rem;margin:.25rem .25rem 0 0}
.sub{color:#8f4a00;font-weight:600;font-size:.86rem} .was{display:block;color:#8f4a00;font-size:.8rem}
cite{font-style:normal;font-size:.8em;color:#4d6358;background:#edf2ef;border-radius:4px;padding:.05rem .35rem;overflow-wrap:anywhere}
.summary{padding:0}.summary>p{margin:0;padding:1rem 1.25rem} .summary dl{margin:0}
.summary dl>div{display:grid;grid-template-columns:11rem 1fr;gap:1rem;padding:.8rem 1.25rem;border-top:1px solid var(--line)}
.summary dt{font-weight:600} .summary dd{margin:0;max-width:85ch} .summary ul{margin:0;padding-left:1.1rem} .summary li+li{margin-top:.25rem}
.summary .attention{background:#fef6e2} .summary sup{line-height:0;font-size:.75em} .summary sup a{text-decoration:none;padding:0 .1rem}
.sources{padding:.8rem 1.25rem;border-top:1px solid var(--line);font-size:.85rem;color:var(--muted)} .sources ol{margin:.25rem 0 0;padding-left:1.4rem}
.sources li:target{background:#fdebc0}
.st{display:inline-block;padding:.15rem .65rem;border-radius:99px;font-size:.82rem;font-weight:600;white-space:nowrap;background:#e6eae8;color:#3c4943}
.draft{background:#fdebc0;color:#6d4700}.approved,.running{background:#d6e6fa;color:#174a80}
.sent,.done{background:#cfe9d9;color:#14492f}.rejected,.failed{background:#f8d9d9;color:#8a1f1f}
.note{border-radius:10px;padding:.8rem 1.1rem;margin:0 0 1rem} .note ul{margin:.3rem 0 0;padding-left:1.2rem}
.note.ok{background:#cfe9d9;color:#14492f}.note.err{background:#f8d9d9;color:#8a1f1f}.note.warn{background:#fdebc0;color:#5a3b00}
label{display:block;font-size:.85rem;color:var(--muted)} input{font:inherit;color:inherit;padding:.45rem .6rem;border:1px solid #a9b6af;border-radius:6px;background:#fff}
label input{display:block;width:100%;margin-top:.2rem} input[type=number]{width:5rem;text-align:right} input.changed{border-color:#b96a00;background:#fff8e8}
.fields{display:grid;grid-template-columns:minmax(150px,1fr) 3fr;gap:.75rem;margin-bottom:.9rem}
button{font:inherit;font-weight:600;padding:.55rem 1.2rem;border-radius:6px;border:1px solid var(--brand);background:var(--brand);color:#fff;cursor:pointer}
button:hover{background:var(--brand-dark)} button.no{background:#fff;color:#8a1f1f;border-color:#c98b8b} button.no:hover{background:#fbeaea}
a:focus-visible,input:focus-visible,button:focus-visible,summary:focus-visible{outline:3px solid #7fb59a;outline-offset:1px}
details{margin-top:1rem} summary{cursor:pointer;color:#8a1f1f;padding:.8rem 1.25rem}
.log{font-size:.88rem;max-height:70vh;overflow:auto;padding:.4rem 1.1rem}
.log div{display:grid;grid-template-columns:4.5rem 6rem 1fr;gap:.6rem;padding:.35rem 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
.log time{color:var(--muted);font-variant-numeric:tabular-nums} .k{font-weight:600;color:var(--muted)}
.k-error{color:#a32020}.k-subagent{color:#6a3d9a}.k-plan{color:#1b5a9c}.k-end{color:#14613c}
@media(max-width:640px){.fields{grid-template-columns:1fr}.summary dl>div{grid-template-columns:1fr;gap:.2rem}.log div{grid-template-columns:4.5rem 1fr}.log div :last-child{grid-column:1/-1}}
"""


def page(title: str, body: str, msg: str = "", kind: str = "ok", body_attrs: str = "", back_link: bool = True) -> HTMLResponse:
    kind = kind if kind in ("ok", "err") else "ok"  # comes from the URL
    note = f'<p class="note {kind}" role="status">{e(msg)}</p>' if msg else ""
    back_html = "<a href='/'>← Všechny objednávky</a>" if back_link else ""
    return HTMLResponse(
        f"<!doctype html><html lang='cs'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
        f"<title>{e(title)} | Bistro U Lípy</title><style>{STYLE}</style></head><body{body_attrs}>"
        "<header><div><a href='/'>Bistro U Lípy</a><span>Týdenní objednávky surovin</span></div></header>"
        f"<main>{note}{back_html}{body}</main></body></html>"
    )


def status_badge(status: str) -> str:
    labels = {"draft": "čeká na schválení", "approved": "schváleno", "sent": "odesláno", "rejected": "zamítnuto",
              "running": "agent běží", "done": "agent hotov", "failed": "běh selhal", "blocked": "běh zastaven pravidlem"}
    return f'<span class="st {e(status)}">{e(labels.get(status, status))}</span>'


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
async def index(msg: str = "", kind: str = "ok"):
    try:
        orders = (await call("list_orders"))["orders"]
        runs = (await call("list_runs"))["runs"]
    except McpError as err:
        return page("Objednávky", "<h1>Objednávky</h1>", str(err), "err", back_link=False)
    run_rows = "".join(
        f"<tr><td><a href='/runs/{e(r['week'])}'>{e(r['week'])}</a></td><td>{status_badge(r['status'])}</td>"
        f"<td class='num'>{r['attempts']}</td><td>{cz_date(r['started_at'])}</td><td>{cz_date(r['finished_at'])}</td>"
        f"<td class='why'>{e(r['message'] or '')}</td></tr>"
        for r in runs
    ) or "<tr><td colspan=6>Agent zatím neběžel.</td></tr>"
    rows = "".join(
        f"<tr><td><a href='/orders/{e(o['week'])}'><b>{e(o['week'])}</b></a><br><small>{week_range(o['week'])}</small></td><td>{status_badge(o['status'])}</td>"
        f"<td class='num'>{czk(o['total_czk'])}</td><td>{cz_date(o['updated_at'])}</td>"
        f"<td>{e(o['approved_by'] or '')}</td><td>{cz_date(o['sent_at'])}</td></tr>"
        for o in orders
    ) or "<tr><td colspan=6>Zatím žádný návrh. Návrh vytváří týdenní běh agenta (CronJob, neděle 20:00).</td></tr>"
    waiting = sum(o["status"] == "draft" for o in orders)
    lead = "Jeden návrh čeká na vaše schválení." if waiting == 1 else f"Na schválení čeká návrhů: {waiting}." if waiting else "Nic nečeká na schválení."
    body = (f"<h1>Objednávky</h1><p class='lead'>{lead}</p><div class='card'><table><thead><tr><th>Týden</th><th>Stav</th>"
            "<th class='num'>Celkem bez DPH</th><th>Změněno</th><th>Schválil</th><th>Odesláno</th></tr></thead>"
            f"{rows}</table></div><h2>Běhy agenta</h2><div class='card'><table><thead><tr><th>Týden</th><th>Stav</th><th class='num'>Pokusy</th>"
            f"<th>Start</th><th>Konec</th><th>Výsledek</th></tr></thead>{run_rows}</table></div>")
    return page("Objednávky", body, msg, kind, back_link=False)


RUN_JS = """
const week = document.body.dataset.week; let last = 0;
const STATUS = {none:'zatím neběžel',running:'agent běží',done:'agent hotov',failed:'běh selhal',blocked:'zastaven pravidlem'};
const KIND = {start:'start',plan:'plán',tool:'nástroj',subagent:'sub-agent',result:'výsledek',error:'CHYBA',info:'info',end:'konec'};
async function poll(){
  try{
    const r = await fetch(`/runs/${week}/events?after_id=${last}`); const d = await r.json();
    const log = document.getElementById('log');
    for (const ev of d.events){
      const [div, t, k, x] = ['div','time','span','span'].map(n => document.createElement(n));
      t.textContent = ev.ts.slice(11); k.className = 'k k-'+ev.kind; k.textContent = KIND[ev.kind]||ev.kind; x.textContent = ev.text;
      div.append(t, k, x); log.append(div); last = ev.id;
    }
    if (d.events.length) log.scrollTop = log.scrollHeight;
    const st = d.run ? d.run.status : 'none';
    document.getElementById('status').textContent = STATUS[st]||st; document.getElementById('status').className = 'st '+st;
    if (st === 'running' || st === 'none') setTimeout(poll, 2000);
    else document.getElementById('done').hidden = false;
  }catch(e){ setTimeout(poll, 5000); }
}
poll();
"""


@app.get("/runs/{week}", response_class=HTMLResponse)
async def run_detail(week: str):
    body = (f"<h1>Průběh agenta pro týden {e(week)} <span id='status' class='st'>…</span></h1>"
            "<p class='lead'>Stránka se sama obnovuje, dokud agent běží. Agent nic neodesílá, výsledkem je návrh ke schválení.</p>"
            f"<p id='done' hidden><a href='/orders/{e(week)}'>Otevřít objednávku</a></p>"
            f"<div id='log' class='card log'></div><script>{RUN_JS}</script>")
    return page(f"Průběh {week}", body, body_attrs=f" data-week='{e(week)}'")


@app.get("/runs/{week}/events")
async def run_events(week: str, after_id: int = 0):
    try:
        return await call("get_run_events", week=week, after_id=after_id)
    except McpError as err:
        return JSONResponse({"week": week, "run": None, "events": [], "error": str(err)}, status_code=502)


# Preview only: the server recomputes every price from the catalog on approval.
ORDER_JS = """
const inputs = [...document.querySelectorAll('input[data-price]')];
const czk = v => Math.round(v).toString().replace(/\\B(?=(\\d{3})+$)/g, '\\u00a0') + ' Kč';
function recount(){
  const groups = {}; let total = 0;
  for (const i of inputs){
    const n = Number(i.value) || 0, price = n * i.dataset.price, row = i.closest('tr');
    row.querySelector('.price').textContent = czk(price);
    row.querySelector('.qty').textContent = Number((n * i.dataset.size).toFixed(3)) + ' ' + i.dataset.unit;
    i.classList.toggle('changed', i.value !== i.defaultValue);
    groups[i.dataset.group] = (groups[i.dataset.group] || 0) + price; total += price;
  }
  for (const g in groups) document.getElementById('group-' + g).textContent = czk(groups[g]);
  document.getElementById('total').textContent = czk(total);
}
inputs.forEach(i => i.addEventListener('input', recount));
"""


@app.get("/orders/{week}", response_class=HTMLResponse)
async def order_detail(week: str, msg: str = "", kind: str = "ok"):
    try:
        o = await call("get_order", week=week)
    except McpError as err:
        return page(week, f"<h1>Objednávka {e(week)}</h1>", str(err), "err")
    editable = o["status"] == "draft"
    warnings = "".join(f"<li>{e(w)}</li>" for w in o["warnings"])

    groups = []
    for n, s in enumerate(o["suppliers"]):
        rows = []
        for l in (x for x in o["lines"] if x["supplier"] == s["supplier"]):
            packs = str(l["packs"])
            if editable:  # data-*: per-pack values, the page previews the new total while the chef types
                packs = (f"<input type='number' min='0' max='200' name='packs_{l['line_id']}' value='{l['packs']}' required "
                         f"aria-label='Počet balení: {e(l['product_name'])}' data-group='{n}' "
                         f"data-price='{l['line_total_czk'] / l['packs']}' data-size='{l['quantity'] / l['packs']}' data-unit='{e(l['unit'])}'>")
            changed = "" if l["packs"] == l["proposed_packs"] else f"<span class='was'>agent navrhl {l['proposed_packs']}</span>"
            sub = f"<div class='sub'>náhrada za: {e(l['substitute_for'])}</div>" if l["substitute_for"] else ""
            tags = "".join(f"<span class='tag'>{e(a.strip())}</span>" for a in (l["allergens"] or "").split(",") if a.strip())
            rows.append(
                f"<tr><td class='item'>{e(l['product_name'])}{sub}<div>{tags}</div></td><td class='num'>{packs}{changed}</td>"
                f"<td class='num qty'>{l['quantity']:g} {e(l['unit'])}</td><td class='num price'>{czk(l['line_total_czk'])}</td>"
                f"<td class='why'>{rich(l['reason'])}</td></tr>")
        groups.append(f"<tbody><tr class='group'><th colspan='3'>{e(s['supplier'])}</th>"
                      f"<th class='num' id='group-{n}'>{czk(s['total_czk'])}</th><th></th></tr>{''.join(rows)}</tbody>")
    table = ("<div class='card'><table><thead><tr><th>Položka a alergeny</th><th class='num'>Balení</th><th class='num'>Množství</th>"
             f"<th class='num'>Cena</th><th>Zdůvodnění agenta</th></tr></thead>{''.join(groups)}</table></div>")

    closures = o.get("closures", [])
    closed = ", ".join(f"{e(c['weekday'])} {cz_date(c['day'])}" for c in closures) or "Otevřeno po–so"
    why_closed = "; ".join(e(c["reason"]) for c in closures) or "žádný svátek"
    body = [f"<h1>Objednávka {e(week)} {status_badge(o['status'])}</h1><p class='lead'>{week_range(week)}</p>",
            "<div class='stats'>"
            f"<div class='card'><span>Celkem bez DPH</span><b id='total'>{czk(o['total_czk'])}</b></div>"
            f"<div class='card'><span>Rozsah</span><b>{len(o['lines'])} položek</b><small>dodavatelů: {len(o['suppliers'])}</small></div>"
            f"<div class='card'><span>Zavřené dny</span><b>{closed}</b><small>{why_closed}</small></div>"
            f"<div class='card'><span>Varování kontroly</span><b>{len(o['warnings']) or 'Žádné'}</b></div></div>",
            f"<div class='note warn'><b>Zkontrolujte před schválením</b><ul>{warnings}</ul></div>" if warnings else ""]
    if o.get("chef_note"):
        body.append(f"<div class='card pad'><b>Poznámka šéfkuchaře</b> ({e(o['approved_by'] or '')}): {e(o['chef_note'])}</div>")
    body.append(f"<h2>Shrnutí agenta</h2><div class='card summary'>{summary_html(o['summary'])}</div>"
                f"<p><a href='/runs/{e(week)}'>Jak agent postupoval</a></p>")
    if editable:
        body.append(
            "<h2>Položky</h2><p class='lead'>Počet balení můžete upravit, 0 položku odebere.</p>"
            f"<form method='post' action='/orders/{e(week)}/approve'>{table}"
            "<h2>Schválení</h2><div class='card pad'><div class='fields'>"
            "<label>Schvaluje<input name='chef' required placeholder='jméno'></label>"
            "<label>Poznámka k úpravám (agent se z ní učí)<input name='note' placeholder='např. hranolky minule došly'></label></div>"
            "<button type='submit'>Schválit a odeslat dodavatelům</button></div></form>"
            f"<details class='card'><summary>Zamítnout návrh</summary><form class='pad' method='post' action='/orders/{e(week)}/reject'>"
            "<div class='fields'><label>Zamítá<input name='chef' required placeholder='jméno'></label>"
            "<label>Důvod<input name='note' required></label></div>"
            f"<button class='no' type='submit'>Zamítnout návrh</button></form></details><script>{ORDER_JS}</script>")
    else:
        body.append(f"<h2>Položky</h2>{table}")
        if o["status"] == "approved":
            body.append(f"<form method='post' action='/orders/{e(week)}/send'><p><button>Odeslat dodavatelům</button></p></form>")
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
    return back(week, f"Schváleno a odesláno dodavatelům: {to}")


@app.post("/orders/{week}/reject")
async def reject(week: str, request: Request):
    form = await request.form()
    try:
        await call("reject_order", week=week, chef=str(form.get("chef", "")), note=str(form.get("note", "")))
    except McpError as err:
        return back(week, f"Zamítnutí selhalo: {err}", "err")
    return back(week, "Návrh zamítnut. Nový návrh vytvoří další běh agenta.")
