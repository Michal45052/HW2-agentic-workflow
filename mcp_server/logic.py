"""Business logic behind the MCP tools - everything the CODE decides.

The model proposes (quantities, packs, suppliers, substitutes, reasons).
This module checks and computes:

  * forecast_needs     - the arithmetic (sales x recipes - stock), never the LLM
  * check_substitute   - rule: a substitute must not add a new allergen to a dish
  * draft_order        - validates every line, computes prices, upserts ONE order per week
  * approve / send     - only a human approves; sending twice is a no-op
  * start_run          - a repeated or retried weekly run cannot create a second order

Functions take an open sqlite3 connection and raise ToolFailure with a
message written for the model (what went wrong + what to do next).
"""

from __future__ import annotations

import sqlite3
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta

from mcp_server import db, rag


class ToolFailure(Exception):
    """A tool cannot do what was asked. The message goes back to the model."""


class ServiceUnavailable(ToolFailure):
    """A dependency (supplier catalog, ...) is temporarily down."""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn").lower().strip()


def _allergens(value: str) -> set[str]:
    return {a.strip() for a in value.split(",") if a.strip()}


# Fault injection (test scenario 3) ------------------------------------------


def maybe_fail(conn: sqlite3.Connection, tool: str) -> None:
    row = conn.execute("SELECT remaining, message FROM faults WHERE tool = ?", (tool,)).fetchone()
    if row and row["remaining"] > 0:
        conn.execute("UPDATE faults SET remaining = remaining - 1 WHERE tool = ?", (tool,))
        conn.commit()
        raise ServiceUnavailable(row["message"])


def inject_fault(conn: sqlite3.Connection, tool: str, times: int, message: str) -> dict:
    conn.execute(
        "INSERT INTO faults VALUES (?,?,?) ON CONFLICT(tool) DO UPDATE SET remaining=excluded.remaining, message=excluded.message",
        (tool, times, message),
    )
    conn.commit()
    return {"tool": tool, "fails_next_calls": times}


# Lookups ----------------------------------------------------------------------


def find_ingredient(conn: sqlite3.Connection, ref: str | int) -> dict:
    """Ingredient by id or by (part of) its name, diacritics-insensitive."""
    if isinstance(ref, int) or (isinstance(ref, str) and ref.strip().isdigit()):
        row = conn.execute("SELECT * FROM ingredients WHERE id = ?", (int(ref),)).fetchone()
        if not row:
            raise ToolFailure(f"Surovina s id {ref} neexistuje.")
        return dict(row)
    wanted = _norm(str(ref))
    all_rows = db.rows(conn.execute("SELECT * FROM ingredients ORDER BY id"))
    exact = [r for r in all_rows if _norm(r["name"]) == wanted]
    if exact:
        return exact[0]
    partial = [r for r in all_rows if wanted in _norm(r["name"])]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        raise ToolFailure(f"Surovina '{ref}' neexistuje. Použij název z receptury nebo id suroviny.")
    names = ", ".join(f"{r['name']} (id {r['id']})" for r in partial)
    raise ToolFailure(f"'{ref}' je nejednoznačné: {names}. Upřesni název nebo použij id.")


def _require_menu(conn: sqlite3.Connection, week: str) -> None:
    db.validate_week(week)
    if not conn.execute("SELECT 1 FROM menu WHERE week = ?", (week,)).fetchone():
        weeks = [r[0] for r in conn.execute("SELECT DISTINCT week FROM menu ORDER BY week")]
        raise ToolFailure(f"Pro týden {week} není v databázi menu. Menu existuje pro: {', '.join(weeks) or 'žádný týden'}.")


# Read tools ---------------------------------------------------------------------


def get_menu(conn: sqlite3.Connection, week: str) -> dict:
    _require_menu(conn, week)
    dishes = db.rows(conn.execute(
        "SELECT d.id AS dish_id, d.name, m.note, m.days AS serve_days FROM menu m JOIN dishes d ON d.id = m.dish_id "
        "WHERE m.week = ? ORDER BY d.id", (week,)))
    for dish in dishes:
        dish["ingredients"] = db.rows(conn.execute(
            "SELECT i.id AS ingredient_id, i.name, r.qty_per_portion, i.unit, i.allergens "
            "FROM recipes r JOIN ingredients i ON i.id = r.ingredient_id WHERE r.dish_id = ? ORDER BY i.id",
            (dish["dish_id"],)))
        dish["allergens"] = sorted(set().union(*(_allergens(i["allergens"]) for i in dish["ingredients"])))
    return {"week": week, "dishes": dishes}


def get_sales(conn: sqlite3.Connection, weeks: int = 4) -> dict:
    weeks = max(1, min(int(weeks), 8))
    last = conn.execute("SELECT MAX(sale_date) FROM sales").fetchone()[0]
    if not last:
        return {"weeks": weeks, "dishes": []}
    end = date.fromisoformat(last)
    start = end - timedelta(days=7 * weeks - 1)
    raw = db.rows(conn.execute(
        "SELECT s.dish_id, d.name, s.sale_date, s.portions FROM sales s JOIN dishes d ON d.id = s.dish_id "
        "WHERE s.sale_date BETWEEN ? AND ? ORDER BY s.dish_id, s.sale_date", (start.isoformat(), end.isoformat())))
    per_dish: dict[int, dict] = {}
    for r in raw:
        d = per_dish.setdefault(r["dish_id"], {"dish_id": r["dish_id"], "name": r["name"], "per_week": defaultdict(int), "total": 0})
        week_index = (date.fromisoformat(r["sale_date"]) - start).days // 7
        d["per_week"][week_index] += r["portions"]
        d["total"] += r["portions"]
        # weekend share helps the model reason about Saturday peaks
        if date.fromisoformat(r["sale_date"]).weekday() >= 4:
            d["fri_sat"] = d.get("fri_sat", 0) + r["portions"]
    result = []
    for d in per_dish.values():
        result.append({
            "dish_id": d["dish_id"], "name": d["name"],
            "portions_per_week": [d["per_week"][i] for i in range(weeks)],
            "avg_per_week": round(d["total"] / weeks, 1),
            "fri_sat_share_pct": round(100 * d.get("fri_sat", 0) / d["total"]) if d["total"] else 0,
        })
    return {"period": f"{start.isoformat()} .. {end.isoformat()}", "weeks": weeks, "dishes": result}


def get_stock(conn: sqlite3.Connection) -> dict:
    items = db.rows(conn.execute(
        "SELECT i.id AS ingredient_id, i.name, s.quantity, i.unit, i.category, s.updated_at "
        "FROM stock s JOIN ingredients i ON i.id = s.ingredient_id ORDER BY i.category, i.name"))
    return {"items": items}


WEEKDAYS_CS = ["pondělí", "úterý", "středa", "čtvrtek", "pátek", "sobota", "neděle"]
WEEKDAY_ABBR = ["po", "út", "st", "čt", "pá", "so", "ne"]
OPEN_WEEKDAYS = {0, 1, 2, 3, 4, 5}  # Mon..Sat, Sunday always closed


def parse_days(text: str) -> set[int]:
    """'čt,pá,so' -> {3, 4, 5}; '' -> every open weekday."""
    days = {WEEKDAY_ABBR.index(t.strip()) for t in (text or "").split(",") if t.strip() in WEEKDAY_ABBR}
    return days or set(OPEN_WEEKDAYS)


def weekday_shares(conn: sqlite3.Connection) -> list[float]:
    """Share of weekly portions sold on each weekday (Mon..Sun), from the sales history."""
    totals = [0] * 7
    for r in conn.execute("SELECT sale_date, SUM(portions) AS p FROM sales GROUP BY sale_date"):
        totals[date.fromisoformat(r["sale_date"]).weekday()] += r["p"]
    s = sum(totals)
    return [t / s if s else 1 / 6 for t in totals]


def set_closed_days(conn: sqlite3.Connection, week: str, days: list[dict]) -> dict:
    """Record the days the bistro is closed in `week` (replaces earlier closures of the week)."""
    _require_menu(conn, week)
    monday = db.week_monday(week)
    valid = {(monday + timedelta(days=i)).isoformat() for i in range(7)}
    rows = []
    for d in days:
        day = str(d.get("date", "")).strip()
        if day not in valid:
            raise ToolFailure(f"Datum '{day}' nepatří do týdne {week} ({monday.isoformat()} .. {(monday + timedelta(days=6)).isoformat()}).")
        rows.append((week, day, str(d.get("reason", "")).strip()[:200] or "zavřeno"))
    order = _order_row(conn, week)
    if order and order["status"] in ("approved", "sent"):
        raise ToolFailure(f"Objednávka {week} je už '{order['status']}', zavírací dny nelze měnit.")
    conn.execute("DELETE FROM closures WHERE week = ?", (week,))
    conn.executemany("INSERT INTO closures VALUES (?,?,?)", rows)
    conn.commit()
    return get_closed_days(conn, week)


def get_closed_days(conn: sqlite3.Connection, week: str) -> dict:
    shares = weekday_shares(conn)
    days = db.rows(conn.execute("SELECT day, reason FROM closures WHERE week = ? ORDER BY day", (week,)))
    for d in days:
        wd = date.fromisoformat(d["day"]).weekday()
        d["weekday"] = WEEKDAYS_CS[wd]
        d["share_of_week_pct"] = round(100 * shares[wd], 1)
    closed = round(sum(d["share_of_week_pct"] for d in days), 1)
    return {"week": week, "closed_days": days, "closed_share_pct": closed, "open_share_pct": round(100 - closed, 1)}


def forecast_needs(conn: sqlite3.Connection, week: str, safety_pct: float = 10, new_dish_portions: int = 50) -> dict:
    """Deterministic need per ingredient for `week`:
    avg weekly portions x (share of the dish's serving days that are open) x recipe x (1+safety) - stock."""
    _require_menu(conn, week)
    safety_pct = max(0.0, min(float(safety_pct), 50.0))
    closures = get_closed_days(conn, week)
    shares = weekday_shares(conn)
    closed_wd = {date.fromisoformat(c["day"]).weekday() for c in closures["closed_days"]}

    def open_factor(serve_days: str) -> float:
        """Share of the dish's usual sales that falls on days the bistro is open this week."""
        serve = parse_days(serve_days)
        total = sum(shares[d] for d in serve)
        return sum(shares[d] for d in serve if d not in closed_wd) / total if total else 0.0

    sales = {d["dish_id"]: d["avg_per_week"] for d in get_sales(conn, 4)["dishes"]}
    menu = get_menu(conn, week)["dishes"]
    stock = {r["ingredient_id"]: r["quantity"] for r in get_stock(conn)["items"]}

    need: dict[int, dict] = {}
    notes = []
    for dish in menu:
        portions = sales.get(dish["dish_id"])
        if portions is None:
            portions = new_dish_portions
            notes.append(f"'{dish['name']}' nemá historii prodejů - počítám s {new_dish_portions} porcemi/týden.")
        factor = open_factor(dish.get("serve_days", ""))
        if factor < 1:
            notes.append(f"'{dish['name']}': {round(100 * factor)} % běžných porcí (zavřené dny"
                         f"{', podává se jen ' + dish['serve_days'] if dish.get('serve_days') else ''}).")
        portions *= factor
        for ing in dish["ingredients"]:
            n = need.setdefault(ing["ingredient_id"], {
                "ingredient_id": ing["ingredient_id"], "name": ing["name"], "unit": ing["unit"],
                "allergens": ing["allergens"], "required": 0.0, "used_in": [],
            })
            n["required"] += portions * ing["qty_per_portion"]
            n["used_in"].append(dish["name"])
    items = []
    for n in need.values():
        required = n["required"] * (1 + safety_pct / 100)
        on_hand = stock.get(n["ingredient_id"], 0.0)
        n["required"] = round(required, 2)
        n["stock"] = on_hand
        n["to_order"] = round(max(0.0, required - on_hand), 2)
        items.append(n)
    items.sort(key=lambda x: (-x["to_order"], x["name"]))
    if closures["closed_days"]:
        days = ", ".join(f"{d['day']} ({d['reason']})" for d in closures["closed_days"])
        notes.append(f"Zavřeno: {days} -> celkem {closures['open_share_pct']} % běžného týdenního prodeje; "
                     "jídla podávaná jen v zavřené dny se nepočítají.")
    return {
        "week": week, "safety_pct": safety_pct,
        "method": "průměr porcí za 4 týdny × podíl otevřených dnů podávání jídla × receptura × (1 + rezerva) − sklad",
        "closed_days": closures["closed_days"], "open_share_pct": closures["open_share_pct"],
        "notes": notes,
        "items": items,
    }


def search_catalog(conn: sqlite3.Connection, ingredient: str | int) -> dict:
    maybe_fail(conn, "search_catalog")
    ing = find_ingredient(conn, ingredient)
    offers = db.rows(conn.execute(
        "SELECT c.id AS catalog_id, c.product_name, c.pack_size, c.price_per_pack, c.available, "
        "s.id AS supplier_id, s.name AS supplier, s.min_order_czk, s.delivery_days, s.terms_doc "
        "FROM catalog c JOIN suppliers s ON s.id = c.supplier_id WHERE c.ingredient_id = ? "
        "ORDER BY c.available DESC, c.price_per_pack / c.pack_size", (ing["id"],)))
    for o in offers:
        o["available"] = bool(o["available"])
        o["price_per_unit"] = round(o["price_per_pack"] / o["pack_size"], 2)
    hint = ""
    if not any(o["available"] for o in offers):
        hint = ("Surovina není dostupná u žádného dodavatele. Najdi náhradu (search_catalog na jinou surovinu, "
                "receptury v dokumentech) a ověř ji nástrojem check_substitute.")
    return {"ingredient": ing, "offers": offers, "hint": hint}


def check_substitute(conn: sqlite3.Connection, original: str | int, substitute: str | int, week: str) -> dict:
    """Rule: a substitute must not add an allergen the dish does not already contain."""
    _require_menu(conn, week)
    orig = find_ingredient(conn, original)
    sub = find_ingredient(conn, substitute)
    sub_allergens = _allergens(sub["allergens"])
    dishes = []
    for dish in get_menu(conn, week)["dishes"]:
        if not any(i["ingredient_id"] == orig["id"] for i in dish["ingredients"]):
            continue
        dish_allergens = set(dish["allergens"])
        added = sorted(sub_allergens - dish_allergens)
        dishes.append({"dish": dish["name"], "dish_allergens": sorted(dish_allergens), "new_allergens": added})
    if not dishes:
        raise ToolFailure(f"'{orig['name']}' se v menu týdne {week} nepoužívá - není co nahrazovat.")
    allowed = all(not d["new_allergens"] for d in dishes)
    return {
        "original": orig["name"], "substitute": sub["name"], "substitute_allergens": sorted(sub_allergens),
        "allowed": allowed, "dishes": dishes,
        "rule": "Náhradní surovina nesmí do jídla přidat nový alergen (nařízení EU 1169/2011, příloha II).",
    }


def get_chef_feedback(conn: sqlite3.Connection, limit: int = 20) -> dict:
    items = db.rows(conn.execute(
        "SELECT f.week, i.name AS ingredient, f.proposed_qty, f.approved_qty, i.unit, f.note "
        "FROM chef_feedback f JOIN ingredients i ON i.id = f.ingredient_id ORDER BY f.id DESC LIMIT ?",
        (max(1, min(int(limit), 50)),)))
    return {"items": items, "how_to_use": "Opravy šéfkuchaře z minulých týdnů. Zohledni je v novém návrhu a zmiň to v důvodu řádku."}


# Orders ---------------------------------------------------------------------------


def _order_row(conn: sqlite3.Connection, week: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM orders WHERE week = ?", (week,)).fetchone()


def get_order(conn: sqlite3.Connection, week: str) -> dict:
    order = _order_row(conn, week)
    if not order:
        raise ToolFailure(f"Pro týden {week} zatím neexistuje žádná objednávka.")
    lines = db.rows(conn.execute(
        "SELECT l.id AS line_id, l.catalog_id, c.product_name, l.supplier_id, s.name AS supplier, "
        "l.ingredient_id, i.name AS ingredient, i.unit, i.allergens, l.packs, l.proposed_packs, c.pack_size, "
        "c.price_per_pack, l.quantity, l.line_total_czk, l.substitute_for_id, si.name AS substitute_for, l.reason "
        "FROM order_lines l JOIN catalog c ON c.id = l.catalog_id JOIN suppliers s ON s.id = l.supplier_id "
        "JOIN ingredients i ON i.id = l.ingredient_id LEFT JOIN ingredients si ON si.id = l.substitute_for_id "
        "WHERE l.order_id = ? ORDER BY s.name, i.name", (order["id"],)))
    by_supplier: dict[str, dict] = {}
    for line in lines:
        s = by_supplier.setdefault(line["supplier"], {"supplier_id": line["supplier_id"], "supplier": line["supplier"], "total_czk": 0.0})
        s["total_czk"] = round(s["total_czk"] + line["line_total_czk"], 2)
    result = dict(order)
    result["warnings"] = [w for w in (order["warnings"] or "").split("\n") if w]
    result["lines"] = lines
    result["suppliers"] = list(by_supplier.values())
    result["total_czk"] = round(sum(s["total_czk"] for s in by_supplier.values()), 2)
    result["closures"] = get_closed_days(conn, week)["closed_days"]
    return result


def list_orders(conn: sqlite3.Connection) -> dict:
    return {"orders": db.rows(conn.execute(
        "SELECT o.week, o.status, o.updated_at, o.approved_by, o.sent_at, "
        "(SELECT ROUND(SUM(line_total_czk), 2) FROM order_lines l WHERE l.order_id = o.id) AS total_czk "
        "FROM orders o ORDER BY o.week DESC"))}


# A draft may leave out a few ingredients (nobody sells them), not a large part of the week.
MAX_MISSING_SHARE = 0.2


def draft_order(conn: sqlite3.Connection, week: str, lines: list[dict], summary: str) -> dict:
    """Validate the proposed lines and save them as THE draft order of the week."""
    _require_menu(conn, week)
    existing = _order_row(conn, week)
    if existing and existing["status"] in ("approved", "sent"):
        raise ToolFailure(
            f"PRAVIDLO: pro týden {week} už existuje objednávka ve stavu '{existing['status']}'. "
            "Za jeden týden se smí odeslat jen jedna objednávka - nový návrh nelze vytvořit. "
            "Ukonči práci a oznam to šéfkuchaři."
        )
    if not lines:
        raise ToolFailure("Objednávka nemá žádné řádky.")
    if not summary or len(summary.strip()) < 20:
        raise ToolFailure("Chybí shrnutí (summary) se zdůvodněním návrhu a citacemi zdrojů. "
                          "Zavolej draft_order znovu se VŠEMI řádky a s vyplněným summary.")
    cited, _ = rag.check_citations(conn, summary)
    _, problems = rag.check_citations(conn, "\n".join([summary, *(str(l.get("reason") or "") for l in lines)]))
    if problems:
        raise ToolFailure("Neplatné citace: " + "; ".join(problems) + ". Oprav je podle pole `citation` ze search_documents "
                          "nebo je vynech, a ulož návrh znovu.")
    if not cited:
        raise ToolFailure("Ve shrnutí (summary) chybí citace dokumentu ve tvaru [zdroj: soubor.md › sekce]. "
                          "Doplň ji podle pole `citation` ze search_documents a ulož návrh znovu.")

    forecast = {i["ingredient_id"]: i for i in forecast_needs(conn, week)["items"]}
    prepared, seen = [], set()
    for n, line in enumerate(lines, start=1):
        cat_id = int(line["catalog_id"])
        if cat_id in seen:
            raise ToolFailure(f"Řádek {n}: katalogová položka {cat_id} je v objednávce dvakrát - slouč řádky.")
        seen.add(cat_id)
        item = conn.execute(
            "SELECT c.*, i.name AS ingredient, i.allergens FROM catalog c JOIN ingredients i ON i.id = c.ingredient_id "
            "WHERE c.id = ?", (cat_id,)).fetchone()
        if not item:
            raise ToolFailure(f"Řádek {n}: katalogová položka {cat_id} neexistuje. Zjisti správné catalog_id nástrojem search_catalog.")
        if not item["available"]:
            raise ToolFailure(
                f"Řádek {n}: '{item['product_name']}' (catalog_id {cat_id}) je u dodavatele vyprodaná. "
                "Vyber jinou nabídku ze search_catalog, případně náhradu ověřenou check_substitute.")
        packs = int(line["packs"])
        if packs < 1 or packs > 200:
            raise ToolFailure(f"Řádek {n}: počet balení musí být 1-200, dostal jsem {packs}.")

        sub_ref = line.get("substitute_for")
        sub_id = None
        if sub_ref not in (None, "", 0):
            check = check_substitute(conn, sub_ref, item["ingredient_id"], week)
            if not check["allowed"]:
                bad = "; ".join(f"{d['dish']}: +{', '.join(d['new_allergens'])}" for d in check["dishes"] if d["new_allergens"])
                raise ToolFailure(
                    f"PRAVIDLO ALERGENŮ: náhrada '{item['ingredient']}' za '{check['original']}' přidá nový alergen ({bad}). "
                    "Taková náhrada je zakázaná. Najdi jinou náhradu.")
            sub_id = find_ingredient(conn, sub_ref)["id"]
        elif item["ingredient_id"] not in forecast:
            raise ToolFailure(
                f"Řádek {n}: '{item['ingredient']}' není v recepturách menu týdne {week}. "
                "Pokud jde o náhradu, vyplň substitute_for (původní surovina).")

        prepared.append({
            "catalog_id": cat_id, "supplier_id": item["supplier_id"], "ingredient_id": item["ingredient_id"],
            "packs": packs, "quantity": round(packs * item["pack_size"], 3),
            "line_total_czk": round(packs * item["price_per_pack"], 2),
            "substitute_for_id": sub_id, "reason": str(line.get("reason", ""))[:500],
        })

    covered = {p["ingredient_id"] for p in prepared} | {p["substitute_for_id"] for p in prepared if p["substitute_for_id"]}
    needed = [f for f in forecast.values() if f["to_order"] > 0]
    missing = [f for f in needed if f["ingredient_id"] not in covered]
    if len(missing) > MAX_MISSING_SHARE * len(needed):
        raise ToolFailure(
            f"NEÚPLNÝ NÁVRH: chybí {len(missing)} z {len(needed)} potřebných surovin, návrh se neuložil. Pošli všechny řádky "
            "v jednom volání. Chybí: " + "; ".join(f"{f['name']} ({f['to_order']} {f['unit']})" for f in missing) + ".")

    # Warnings: the order is saved, but the agent (and the chef) should see these.
    warnings = []
    for f in missing:
        warnings.append(f"Chybí řádek pro '{f['name']}' (potřeba doobjednat {f['to_order']} {f['unit']}).")
    for p in prepared:
        f = forecast.get(p["substitute_for_id"] or p["ingredient_id"])
        if f and f["to_order"] > 0 and p["quantity"] > 2 * f["to_order"] + 5:
            warnings.append(f"'{f['name']}': objednáno {p['quantity']} {f['unit']}, potřeba jen {f['to_order']} - zkontroluj.")
    totals: dict[int, float] = defaultdict(float)
    for p in prepared:
        totals[p["supplier_id"]] += p["line_total_czk"]
    for sup in db.rows(conn.execute("SELECT id, name, min_order_czk FROM suppliers")):
        if sup["id"] in totals and totals[sup["id"]] < sup["min_order_czk"]:
            warnings.append(
                f"{sup['name']}: objednávka {totals[sup['id']]:.0f} Kč je pod minimem {sup['min_order_czk']} Kč "
                "(viz obchodní podmínky - příplatek za dopravu).")

    now = _now()
    if existing:
        order_id = existing["id"]
        conn.execute("DELETE FROM order_lines WHERE order_id = ?", (order_id,))
        conn.execute(
            "UPDATE orders SET status='draft', summary=?, warnings=?, updated_at=?, approved_by=NULL, "
            "approved_at=NULL, chef_note=NULL WHERE id=?", (summary, "\n".join(warnings), now, order_id))
    else:
        order_id = conn.execute(
            "INSERT INTO orders (week, status, summary, warnings, created_at, updated_at) VALUES (?, 'draft', ?, ?, ?, ?)",
            (week, summary, "\n".join(warnings), now, now)).lastrowid
    conn.executemany(
        "INSERT INTO order_lines (order_id, catalog_id, supplier_id, ingredient_id, packs, quantity, line_total_czk, "
        "substitute_for_id, reason, proposed_packs) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(order_id, p["catalog_id"], p["supplier_id"], p["ingredient_id"], p["packs"], p["quantity"],
          p["line_total_czk"], p["substitute_for_id"], p["reason"], p["packs"]) for p in prepared])
    conn.commit()
    order = get_order(conn, week)
    order["next_step"] = ("Návrh je uložen a čeká na schválení šéfkuchařem. "
                          + ("Oprav varování a zavolej draft_order znovu, nebo je vysvětli v summary." if warnings else ""))
    return order


def approve_order(conn: sqlite3.Connection, week: str, chef: str, packs: dict[int, int] | None = None, note: str = "") -> dict:
    """Human decision. Changed pack counts are stored as chef feedback (long-term memory)."""
    order = _order_row(conn, week)
    if not order:
        raise ToolFailure(f"Pro týden {week} neexistuje objednávka.")
    if order["status"] != "draft":
        raise ToolFailure(f"Objednávku ve stavu '{order['status']}' nelze schválit (schvaluje se jen 'draft').")
    if not chef.strip():
        raise ToolFailure("Schválení musí mít jméno schvalovatele.")
    now = _now()
    for line_id, new_packs in (packs or {}).items():
        line = conn.execute(
            "SELECT l.*, c.pack_size, c.price_per_pack FROM order_lines l JOIN catalog c ON c.id = l.catalog_id "
            "WHERE l.id = ? AND l.order_id = ?", (int(line_id), order["id"])).fetchone()
        if not line:
            raise ToolFailure(f"Řádek {line_id} do objednávky {week} nepatří.")
        new_packs = int(new_packs)
        if new_packs == line["packs"]:
            continue
        if new_packs <= 0:
            conn.execute("DELETE FROM order_lines WHERE id = ?", (line["id"],))
        else:
            conn.execute(
                "UPDATE order_lines SET packs=?, quantity=?, line_total_czk=? WHERE id=?",
                (new_packs, round(new_packs * line["pack_size"], 3), round(new_packs * line["price_per_pack"], 2), line["id"]))
        conn.execute(
            "INSERT INTO chef_feedback (week, ingredient_id, proposed_qty, approved_qty, note, created_at) VALUES (?,?,?,?,?,?)",
            (week, line["ingredient_id"], line["proposed_packs"] * line["pack_size"],
             max(new_packs, 0) * line["pack_size"], note or "úprava při schválení", now))
    conn.execute(
        "UPDATE orders SET status='approved', approved_by=?, approved_at=?, chef_note=?, updated_at=? WHERE id=?",
        (chef, now, note, now, order["id"]))
    conn.commit()
    return get_order(conn, week)


def reject_order(conn: sqlite3.Connection, week: str, chef: str, note: str) -> dict:
    order = _order_row(conn, week)
    if not order or order["status"] != "draft":
        raise ToolFailure("Zamítnout lze jen existující návrh ve stavu 'draft'.")
    now = _now()
    conn.execute("UPDATE orders SET status='rejected', approved_by=?, chef_note=?, updated_at=? WHERE id=?",
                 (chef, note, now, order["id"]))
    conn.commit()
    return get_order(conn, week)


def send_order(conn: sqlite3.Connection, week: str) -> dict:
    """Send the approved order to every supplier. Idempotent: a second call sends nothing."""
    order = _order_row(conn, week)
    if not order:
        raise ToolFailure(f"Pro týden {week} neexistuje objednávka.")
    if order["status"] == "sent":
        return {"week": week, "already_sent": True, "sent_at": order["sent_at"], "emails": []}
    if order["status"] != "approved":
        raise ToolFailure(f"Odeslat lze jen schválenou objednávku (stav je '{order['status']}'). Schvaluje šéfkuchař.")
    full = get_order(conn, week)
    now = _now()
    emails = []
    for sup in full["suppliers"]:
        info = conn.execute("SELECT email FROM suppliers WHERE id = ?", (sup["supplier_id"],)).fetchone()
        body_lines = [f"Objednávka Bistro U Lípy, týden {week}", ""]
        body_lines += [f"- {l['product_name']}: {l['packs']} bal. ({l['quantity']} {l['unit']})"
                       for l in full["lines"] if l["supplier_id"] == sup["supplier_id"]]
        body_lines += ["", f"Celkem bez DPH: {sup['total_czk']:.2f} Kč"]
        cur = conn.execute(
            "INSERT OR IGNORE INTO outbox (order_id, supplier_id, email, body, sent_at) VALUES (?,?,?,?,?)",
            (order["id"], sup["supplier_id"], info["email"], "\n".join(body_lines), now))
        if cur.rowcount:
            emails.append({"to": info["email"], "supplier": sup["supplier"], "total_czk": sup["total_czk"]})
    conn.execute("UPDATE orders SET status='sent', sent_at=?, updated_at=? WHERE id=?", (now, now, order["id"]))
    conn.commit()
    return {"week": week, "already_sent": False, "sent_at": now, "emails": emails}


# Weekly run bookkeeping (called by weekly_run.py - code, not the model) -----------


def start_run(conn: sqlite3.Connection, week: str, force: bool = False) -> dict:
    db.validate_week(week)
    order = _order_row(conn, week)
    run = conn.execute("SELECT * FROM runs WHERE week = ?", (week,)).fetchone()
    now = _now()
    reason = ""
    if order and order["status"] in ("approved", "sent"):
        reason = f"Objednávka pro {week} je už '{order['status']}'. Pravidlo: jen jedna objednávka za týden."
    elif order and order["status"] == "draft" and run and run["status"] == "done" and not force:
        reason = f"Návrh pro {week} už existuje a čeká na schválení šéfkuchařem. (Nový návrh: --force.)"
    if reason:
        conn.execute(
            "INSERT INTO runs (week, status, attempts, started_at, finished_at, message) VALUES (?, 'blocked', 1, ?, ?, ?) "
            "ON CONFLICT(week) DO UPDATE SET message=excluded.message",
            (week, now, now, reason))
        conn.commit()
        return {"week": week, "allowed": False, "reason": reason}
    conn.execute(
        "INSERT INTO runs (week, status, attempts, started_at, message) VALUES (?, 'running', 1, ?, '') "
        "ON CONFLICT(week) DO UPDATE SET status='running', attempts=attempts+1, started_at=excluded.started_at, finished_at=NULL",
        (week, now))
    conn.commit()
    attempts = conn.execute("SELECT attempts FROM runs WHERE week = ?", (week,)).fetchone()[0]
    return {"week": week, "allowed": True, "attempt": attempts}


def finish_run(conn: sqlite3.Connection, week: str, status: str, message: str = "") -> dict:
    if status not in ("done", "failed"):
        raise ToolFailure("status musí být 'done' nebo 'failed'.")
    conn.execute("UPDATE runs SET status=?, finished_at=?, message=? WHERE week=?", (status, _now(), message[:2000], week))
    conn.commit()
    return {"week": week, "status": status}


# Run progress (written by weekly_run.py, read by the web) -------------------------

EVENT_KINDS = {"start", "plan", "tool", "subagent", "result", "error", "info", "end"}


def add_run_events(conn: sqlite3.Connection, week: str, events: list[dict]) -> dict:
    db.validate_week(week)
    rows = []
    for e in events[:200]:
        kind = str(e.get("kind", "info"))
        rows.append((week, str(e.get("ts") or _now()), kind if kind in EVENT_KINDS else "info", str(e.get("text", ""))[:1000]))
    conn.executemany("INSERT INTO run_events (week, ts, kind, text) VALUES (?,?,?,?)", rows)
    conn.commit()
    return {"week": week, "added": len(rows)}


def get_run_events(conn: sqlite3.Connection, week: str, after_id: int = 0) -> dict:
    db.validate_week(week)
    run = conn.execute("SELECT status, attempts, started_at, finished_at, message FROM runs WHERE week = ?", (week,)).fetchone()
    events = db.rows(conn.execute(
        "SELECT id, ts, kind, text FROM run_events WHERE week = ? AND id > ? ORDER BY id LIMIT 500", (week, int(after_id))))
    return {"week": week, "run": dict(run) if run else None, "events": events}


def list_runs(conn: sqlite3.Connection) -> dict:
    return {"runs": db.rows(conn.execute(
        "SELECT r.week, r.status, r.attempts, r.started_at, r.finished_at, r.message, "
        "(SELECT COUNT(*) FROM run_events e WHERE e.week = r.week) AS events "
        "FROM runs r ORDER BY r.week DESC"))}
