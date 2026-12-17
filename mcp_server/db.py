"""SQLite database of the restaurant: schema, connection and ISO-week helpers.

Only the MCP server opens this file. The agent and the web UI reach the data
through MCP tools, so in Kubernetes exactly one pod mounts the volume
(a SQLite file on a ReadWriteOnce PVC must have a single writer).
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, timedelta
from pathlib import Path

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).resolve().parents[1] / "var" / "restaurant.db"))

SCHEMA = """
PRAGMA foreign_keys = ON;

-- Master data -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingredients (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    unit       TEXT NOT NULL,              -- kg | l | ks
    category   TEXT NOT NULL,              -- maso, zelenina, mlecne, suche, ryby, pecivo
    allergens  TEXT NOT NULL DEFAULT ''    -- comma separated, EU 1169/2011 Annex II names
);

CREATE TABLE IF NOT EXISTS stock (
    ingredient_id INTEGER PRIMARY KEY REFERENCES ingredients(id),
    quantity      REAL NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dishes (
    id    INTEGER PRIMARY KEY,
    name  TEXT NOT NULL UNIQUE,
    price_czk INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS recipes (
    dish_id          INTEGER NOT NULL REFERENCES dishes(id),
    ingredient_id    INTEGER NOT NULL REFERENCES ingredients(id),
    qty_per_portion  REAL NOT NULL,        -- in the ingredient's unit
    PRIMARY KEY (dish_id, ingredient_id)
);

CREATE TABLE IF NOT EXISTS sales (
    sale_date TEXT NOT NULL,               -- YYYY-MM-DD
    dish_id   INTEGER NOT NULL REFERENCES dishes(id),
    portions  INTEGER NOT NULL,
    PRIMARY KEY (sale_date, dish_id)
);

CREATE TABLE IF NOT EXISTS menu (
    week     TEXT NOT NULL,                -- ISO week, e.g. 2026-W52
    dish_id  INTEGER NOT NULL REFERENCES dishes(id),
    note     TEXT NOT NULL DEFAULT '',
    days     TEXT NOT NULL DEFAULT '',     -- serving days 'čt,pá,so'; '' = every open day
    PRIMARY KEY (week, dish_id)
);

CREATE TABLE IF NOT EXISTS suppliers (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,
    email          TEXT NOT NULL,
    min_order_czk  INTEGER NOT NULL,
    delivery_days  TEXT NOT NULL,          -- e.g. "út,pá"
    terms_doc      TEXT NOT NULL           -- file in data/docs with the full terms
);

CREATE TABLE IF NOT EXISTS catalog (
    id             INTEGER PRIMARY KEY,
    supplier_id    INTEGER NOT NULL REFERENCES suppliers(id),
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients(id),
    product_name   TEXT NOT NULL,
    pack_size      REAL NOT NULL,          -- in the ingredient's unit
    price_per_pack REAL NOT NULL,          -- CZK without VAT
    available      INTEGER NOT NULL DEFAULT 1
);

-- Workflow state ----------------------------------------------------------
-- One row per ISO week. UNIQUE(week) is the hard guarantee behind the rule
-- "only one order per week": a second run cannot create a second order.
CREATE TABLE IF NOT EXISTS orders (
    id           INTEGER PRIMARY KEY,
    week         TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL CHECK (status IN ('draft','approved','sent','rejected')),
    summary      TEXT NOT NULL DEFAULT '',
    warnings     TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    approved_by  TEXT,
    approved_at  TEXT,
    chef_note    TEXT,
    sent_at      TEXT
);

CREATE TABLE IF NOT EXISTS order_lines (
    id                 INTEGER PRIMARY KEY,
    order_id           INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    catalog_id         INTEGER NOT NULL REFERENCES catalog(id),
    supplier_id        INTEGER NOT NULL REFERENCES suppliers(id),
    ingredient_id      INTEGER NOT NULL REFERENCES ingredients(id),
    packs              INTEGER NOT NULL CHECK (packs > 0),
    quantity           REAL NOT NULL,
    line_total_czk     REAL NOT NULL,
    substitute_for_id  INTEGER REFERENCES ingredients(id),
    reason             TEXT NOT NULL DEFAULT '',
    proposed_packs     INTEGER NOT NULL      -- what the agent proposed (chef may change packs)
);

-- What was "sent" to suppliers. UNIQUE(order_id, supplier_id): re-sending is a no-op.
CREATE TABLE IF NOT EXISTS outbox (
    id           INTEGER PRIMARY KEY,
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    supplier_id  INTEGER NOT NULL REFERENCES suppliers(id),
    email        TEXT NOT NULL,
    body         TEXT NOT NULL,
    sent_at      TEXT NOT NULL,
    UNIQUE (order_id, supplier_id)
);

-- One row per weekly run (the CronJob may fire, retry or be started by hand).
CREATE TABLE IF NOT EXISTS runs (
    week         TEXT PRIMARY KEY,
    status       TEXT NOT NULL,            -- running | done | failed | blocked
    attempts     INTEGER NOT NULL DEFAULT 0,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    message      TEXT NOT NULL DEFAULT ''
);

-- Days the bistro is closed in a week (holidays). Proposed by the agent from the
-- public holiday calendar (fetch MCP) + the internal policy; used by forecast_needs.
CREATE TABLE IF NOT EXISTS closures (
    week    TEXT NOT NULL,
    day     TEXT NOT NULL,                 -- YYYY-MM-DD
    reason  TEXT NOT NULL,
    PRIMARY KEY (week, day)
);

-- Progress of a weekly run (what the agent is doing), shown live in the web UI.
CREATE TABLE IF NOT EXISTS run_events (
    id    INTEGER PRIMARY KEY,
    week  TEXT NOT NULL,
    ts    TEXT NOT NULL,
    kind  TEXT NOT NULL,
    text  TEXT NOT NULL
);

-- Long-term memory: the chef's corrections of past proposals.
CREATE TABLE IF NOT EXISTS chef_feedback (
    id             INTEGER PRIMARY KEY,
    week           TEXT NOT NULL,
    ingredient_id  INTEGER NOT NULL REFERENCES ingredients(id),
    proposed_qty   REAL NOT NULL,
    approved_qty   REAL NOT NULL,
    note           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL
);

-- Fault injection for test scenario 3 ("a tool fails / a service is down").
CREATE TABLE IF NOT EXISTS faults (
    tool       TEXT PRIMARY KEY,
    remaining  INTEGER NOT NULL,           -- how many next calls fail
    message    TEXT NOT NULL
);

-- RAG: document chunks with a full-text index (FTS5, BM25 ranking).
CREATE TABLE IF NOT EXISTS doc_chunks (
    id       INTEGER PRIMARY KEY,
    source   TEXT NOT NULL,                -- file name in data/docs
    title    TEXT NOT NULL,                -- document title (# heading)
    section  TEXT NOT NULL,                -- section heading (## heading)
    content  TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
    title, section, content,
    content='doc_chunks', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
"""


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open the database (creating the schema if needed)."""
    db_path = Path(path or DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Additive migrations for databases created by an older version (e.g. on the k3d PVC)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(menu)")}
    if "days" not in cols:
        conn.execute("ALTER TABLE menu ADD COLUMN days TEXT NOT NULL DEFAULT ''")
        conn.commit()


def rows(cursor: sqlite3.Cursor) -> list[dict]:
    return [dict(r) for r in cursor.fetchall()]


# ISO weeks -----------------------------------------------------------------


def iso_week(d: date) -> str:
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


def next_week(today: date | None = None) -> str:
    """The week the Sunday run orders for: the ISO week after `today`."""
    today = today or date.today()
    return iso_week(today + timedelta(days=7))


def week_monday(week: str) -> date:
    year, w = week.split("-W")
    return date.fromisocalendar(int(year), int(w), 1)


def validate_week(week: str) -> str:
    try:
        week_monday(week)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Neplatný týden '{week}', očekávám formát RRRR-Www, např. 2026-W52.") from e
    return week
