"""Create the test data: a fictional Czech bistro "Bistro U Lípy" and its suppliers.

    uv run python -m mcp_server.seed                     # reset + fill, dates relative to today
    uv run python -m mcp_server.seed --today 2026-12-20  # pin "today" (a Sunday)
    uv run python -m mcp_server.seed --scenario cream-out  # + scenario tweak (see SCENARIOS)

Everything is deterministic (random seed 42), so tests and scenarios always
see the same numbers. All companies and people here are fictional.
"""

from __future__ import annotations

import argparse
import random
from datetime import date, datetime, timedelta

from mcp_server import db

# (id, name, unit, category, allergens)
INGREDIENTS = [
    (1, "Hovězí zadní", "kg", "maso", ""),
    (2, "Hovězí plec", "kg", "maso", ""),
    (3, "Kuřecí prsa", "kg", "maso", ""),
    (4, "Losos filet", "kg", "ryby", "ryby"),
    (5, "Smetana na vaření 31 %", "l", "mlecne", "mléko"),
    (6, "Máslo", "kg", "mlecne", "mléko"),
    (7, "Eidam 30 %", "kg", "mlecne", "mléko"),
    (8, "Parmazán", "kg", "mlecne", "mléko"),
    (9, "Mléko polotučné", "l", "mlecne", "mléko"),
    (10, "Tvaroh", "kg", "mlecne", "mléko"),
    (11, "Vejce", "ks", "chlazene", "vejce"),
    (12, "Hladká mouka", "kg", "suche", "lepek"),
    (13, "Strouhanka", "kg", "suche", "lepek"),
    (14, "Rýže jasmínová", "kg", "suche", ""),
    (15, "Rýže arborio", "kg", "suche", ""),
    (16, "Houskový knedlík", "kg", "pecivo", "lepek,vejce,mléko"),
    (17, "Chléb konzumní", "kg", "pecivo", "lepek"),
    (18, "Brambory", "kg", "zelenina", ""),
    (19, "Hranolky mražené", "kg", "mrazene", ""),
    (20, "Cibule", "kg", "zelenina", ""),
    (21, "Mrkev", "kg", "zelenina", ""),
    (22, "Celer bulva", "kg", "zelenina", "celer"),
    (23, "Česnek", "kg", "zelenina", ""),
    (24, "Římský salát", "ks", "zelenina", ""),
    (25, "Žampiony", "kg", "zelenina", ""),
    (26, "Citrony", "kg", "zelenina", ""),
    (27, "Paprika mletá sladká", "kg", "suche", ""),
    (28, "Majonéza", "kg", "suche", "vejce,hořčice"),
    (29, "Tatarská omáčka", "kg", "suche", "vejce,hořčice"),
    (30, "Caesar dresink", "l", "suche", "vejce,ryby,hořčice,mléko"),
    (31, "Krutony", "kg", "pecivo", "lepek"),
    (32, "Řepkový olej", "l", "suche", ""),
    # Not in any recipe - possible substitutes the agent may find in the catalog.
    (33, "Smetana ke šlehání 33 %", "l", "mlecne", "mléko"),
    (34, "Sójová alternativa smetany", "l", "suche", "sója"),
    (35, "Panko strouhanka", "kg", "suche", "lepek"),
]

# (id, name, price)
DISHES = [
    (1, "Svíčková na smetaně, houskový knedlík", 229),
    (2, "Kuřecí řízek, bramborový salát", 199),
    (3, "Hovězí guláš, chléb", 189),
    (4, "Smažený sýr, hranolky, tatarská omáčka", 179),
    (5, "Losos, bylinkové máslo, jasmínová rýže", 289),
    (6, "Caesar salát s kuřecím masem", 209),
    (7, "Česnečka s krutony", 69),
    (8, "Houbové rizoto s parmazánem", 199),
    (9, "Palačinky s tvarohem", 119),
]

# dish_id -> {ingredient_id: qty per portion}
RECIPES = {
    1: {1: 0.15, 5: 0.08, 21: 0.05, 22: 0.03, 20: 0.03, 6: 0.01, 16: 0.2},
    2: {3: 0.15, 12: 0.02, 11: 0.5, 13: 0.04, 18: 0.25, 28: 0.05, 20: 0.02, 32: 0.05},
    3: {2: 0.18, 20: 0.1, 27: 0.005, 17: 0.1, 32: 0.02, 23: 0.005},
    4: {7: 0.12, 12: 0.02, 11: 0.5, 13: 0.04, 19: 0.2, 29: 0.05, 32: 0.05},
    5: {4: 0.16, 6: 0.02, 14: 0.08, 26: 0.03},
    6: {24: 0.5, 3: 0.1, 8: 0.02, 31: 0.03, 30: 0.04},
    7: {23: 0.015, 18: 0.1, 31: 0.02, 20: 0.02, 6: 0.005},
    8: {15: 0.1, 25: 0.15, 8: 0.025, 6: 0.02, 20: 0.03, 5: 0.03},
    9: {12: 0.06, 9: 0.15, 11: 1.0, 10: 0.08, 6: 0.01},
}

# average portions per week in the last 4 weeks (dish 8 is new - no history)
WEEKLY_PORTIONS = {1: 110, 2: 160, 3: 120, 4: 140, 5: 60, 6: 80, 7: 150, 9: 70}
# Mon..Sat share of the week (the bistro is closed on Sunday)
DAY_SHARE = [0.13, 0.14, 0.15, 0.17, 0.22, 0.19, 0.0]

# next week's menu: (dish_id, note)
NEXT_MENU = [
    (1, ""), (2, ""), (3, ""), (4, ""), (5, "jen čt-so|čt,pá,so"), (6, ""), (7, ""),
    (8, "NOVINKA - bez historie prodejů, šéfkuchař odhaduje 50 porcí/týden"),
]

STOCK = {
    1: 3.0, 2: 2.0, 3: 4.0, 4: 1.0, 5: 2.0, 6: 3.0, 7: 5.0, 8: 1.5, 9: 4.0, 10: 2.0,
    11: 60, 12: 15.0, 13: 2.0, 14: 6.0, 15: 0.0, 16: 4.0, 17: 2.0, 18: 25.0, 19: 10.0,
    20: 8.0, 21: 3.0, 22: 1.0, 23: 1.0, 24: 6, 25: 0.0, 26: 1.0, 27: 0.8, 28: 2.0,
    29: 1.5, 30: 1.0, 31: 1.0, 32: 10.0, 33: 0.0, 34: 0.0, 35: 0.0,
}

# (id, name, email, min order CZK, delivery days, terms document)
SUPPLIERS = [
    (1, "Řeznictví Novák s.r.o.", "objednavky@reznictvi-novak.example", 2000, "út,pá", "podminky_reznictvi_novak.md"),
    (2, "Zelenina Hanák", "hanak@zelenina-hanak.example", 1000, "po,st,pá", "podminky_zelenina_hanak.md"),
    (3, "Mlékárna Vysočina a.s.", "gastro@mlekarna-vysocina.example", 1500, "út,čt", "podminky_mlekarna_vysocina.md"),
    (4, "Gastro Plus velkoobchod", "obchod@gastroplus.example", 3000, "st", "podminky_gastro_plus.md"),
]

# (id, supplier, ingredient, product name, pack size, price per pack)
CATALOG = [
    (101, 1, 1, "Hovězí zadní bez kosti, vakuum 1 kg", 1.0, 389),
    (102, 1, 2, "Hovězí plec, vakuum 1 kg", 1.0, 249),
    (103, 1, 3, "Kuřecí prsní řízky 2 kg", 2.0, 398),
    (201, 2, 18, "Brambory varný typ B, pytel 25 kg", 25.0, 375),
    (202, 2, 20, "Cibule žlutá, síť 10 kg", 10.0, 190),
    (203, 2, 21, "Mrkev, 5 kg", 5.0, 115),
    (204, 2, 22, "Celer bulva, 1 kg", 1.0, 39),
    (205, 2, 23, "Česnek, 1 kg", 1.0, 120),
    (206, 2, 24, "Salát římský, karton 6 ks", 6.0, 180),
    (207, 2, 25, "Žampiony bílé, 2 kg", 2.0, 156),
    (208, 2, 26, "Citrony, 1 kg", 1.0, 52),
    (301, 3, 5, "Smetana na vaření 31 %, 1 l", 1.0, 89),
    (302, 3, 33, "Smetana ke šlehání 33 %, 1 l", 1.0, 99),
    (303, 3, 6, "Máslo 82 %, 1 kg", 1.0, 239),
    (304, 3, 7, "Eidam 30 % blok, 1 kg", 1.0, 179),
    (305, 3, 9, "Mléko polotučné 1,5 %, 1 l", 1.0, 25),
    (306, 3, 10, "Tvaroh polotučný, 1 kg", 1.0, 109),
    (307, 3, 11, "Vejce M, proklad 30 ks", 30.0, 165),
    (308, 3, 8, "Parmazán 24 měsíců, 1 kg", 1.0, 489),
    (401, 4, 12, "Mouka hladká 00, 10 kg", 10.0, 179),
    (402, 4, 13, "Strouhanka, 5 kg", 5.0, 245),
    (403, 4, 35, "Panko strouhanka, 1 kg", 1.0, 119),
    (404, 4, 14, "Rýže jasmínová, 5 kg", 5.0, 295),
    (405, 4, 15, "Rýže arborio, 1 kg", 1.0, 89),
    (406, 4, 16, "Houskový knedlík, 1 kg", 1.0, 59),
    (407, 4, 17, "Chléb konzumní, 1 kg", 1.0, 49),
    (408, 4, 19, "Hranolky mražené 9 mm, 10 kg", 10.0, 389),
    (409, 4, 27, "Paprika mletá sladká, 0,5 kg", 0.5, 95),
    (410, 4, 28, "Majonéza 80 %, 5 kg", 5.0, 399),
    (411, 4, 29, "Tatarská omáčka, 5 kg", 5.0, 419),
    (412, 4, 30, "Caesar dresink, 1 l", 1.0, 189),
    (413, 4, 31, "Krutony česnekové, 1 kg", 1.0, 129),
    (414, 4, 32, "Řepkový olej, 10 l", 10.0, 449),
    (415, 4, 4, "Losos filet s kůží, chlazený, 1 kg", 1.0, 459),
    (416, 4, 34, "Sójová alternativa smetany na vaření, 1 l", 1.0, 79),
    (417, 4, 5, "Smetana na vaření 31 %, 1 l (velkoobchod)", 1.0, 95),
    (418, 4, 3, "Kuřecí prsa, 5 kg", 5.0, 925),
    (419, 4, 8, "Parmazán strouhaný, 1 kg", 1.0, 459),
]

# Long-term memory: corrections the chef made in past weeks.
# (weeks ago, ingredient, proposed qty, approved qty, note)
FEEDBACK = [
    (3, 4, 12.0, 9.0, "Losos v pátek zbyl. Rybu objednávej střídměji, vydrží max. 3 dny."),
    (2, 23, 3.0, 2.0, "Česnek máme na skladě dost, zbytečně velká zásoba."),
    (1, 19, 20.0, 30.0, "Hranolky došly v sobotu. Smažený sýr se o víkendu prodává víc, přidej rezervu."),
]

# Scenario tweaks applied on top of the base data.
SCENARIOS = {
    "base": "běžný týden - vše dostupné",
    "cream-out": "smetana na vaření 31 % je vyprodaná u všech dodavatelů -> agent musí najít náhradu bez nového alergenu",
    "catalog-down": "katalog dodavatelů (search_catalog) první 2 volání selže -> agent musí na chybu reagovat",
}


def reset(conn) -> None:
    tables = [
        "run_events", "closures", "faults", "chef_feedback", "runs", "outbox", "order_lines", "orders", "catalog",
        "suppliers", "menu", "sales", "recipes", "dishes", "stock", "ingredients",
    ]
    for t in tables:
        conn.execute(f"DELETE FROM {t}")


def seed(conn, today: date, scenario: str = "base") -> dict:
    if scenario not in SCENARIOS:
        raise SystemExit(f"neznámý scénář {scenario!r}; možnosti: {', '.join(SCENARIOS)}")
    rnd = random.Random(42)
    now = datetime.now().isoformat(timespec="seconds")
    reset(conn)

    conn.executemany("INSERT INTO ingredients VALUES (?,?,?,?,?)", INGREDIENTS)
    conn.executemany("INSERT INTO stock VALUES (?,?,?)", [(i, q, now) for i, q in STOCK.items()])
    conn.executemany("INSERT INTO dishes VALUES (?,?,?)", DISHES)
    conn.executemany(
        "INSERT INTO recipes VALUES (?,?,?)",
        [(d, i, q) for d, parts in RECIPES.items() for i, q in parts.items()],
    )

    # 28 days of sales ending yesterday
    sales = []
    for back in range(28, 0, -1):
        day = today - timedelta(days=back)
        share = DAY_SHARE[day.weekday()]
        if share == 0:
            continue
        for dish_id, weekly in WEEKLY_PORTIONS.items():
            portions = round(weekly * share * rnd.uniform(0.85, 1.15))
            sales.append((day.isoformat(), dish_id, portions))
    conn.executemany("INSERT INTO sales VALUES (?,?,?)", sales)

    week = db.next_week(today)
    # note "text|days": days = structured serving days the forecast uses
    conn.executemany("INSERT INTO menu (week, dish_id, note, days) VALUES (?,?,?,?)",
                     [(week, d, *(n.split("|") + [""])[:2]) for d, n in NEXT_MENU])
    conn.executemany("INSERT INTO suppliers VALUES (?,?,?,?,?,?)", SUPPLIERS)
    conn.executemany(
        "INSERT INTO catalog (id, supplier_id, ingredient_id, product_name, pack_size, price_per_pack) "
        "VALUES (?,?,?,?,?,?)",
        CATALOG,
    )
    conn.executemany(
        "INSERT INTO chef_feedback (week, ingredient_id, proposed_qty, approved_qty, note, created_at) "
        "VALUES (?,?,?,?,?,?)",
        [(db.iso_week(today - timedelta(weeks=w)), i, p, a, n, now) for w, i, p, a, n in FEEDBACK],
    )

    if scenario == "cream-out":
        conn.execute("UPDATE catalog SET available = 0 WHERE ingredient_id = 5")
    elif scenario == "catalog-down":
        conn.execute(
            "INSERT INTO faults VALUES ('search_catalog', 2, "
            "'Katalog dodavatelů neodpovídá (HTTP 503 Service Unavailable). Zkus to znovu později.')"
        )
    conn.commit()
    return {"today": today.isoformat(), "week": week, "scenario": scenario, "sales_rows": len(sales)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    parser.add_argument("--scenario", default="base", choices=list(SCENARIOS))
    args = parser.parse_args()
    with db.connect() as conn:
        info = seed(conn, args.today, args.scenario)
    from mcp_server import rag

    with db.connect() as conn:
        info["doc_chunks"] = rag.build_index(conn)
    print(f"seed OK -> {db.DB_PATH}: {info}")
    print(f"scénář '{args.scenario}': {SCENARIOS[args.scenario]}")


if __name__ == "__main__":
    main()
