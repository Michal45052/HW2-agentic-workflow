"""RAG over the restaurant's documents: SQLite FTS5 full-text index, BM25 ranking.

Why full-text and not vectors: the documents are short Czech texts full of
exact terms (supplier names, allergen names, "minimální objednávka"), the
index lives in the same SQLite file as the data, and the whole thing runs in
the cluster with no embedding model or embedding API. Czech inflection
("smetana" / "smetanu" / "smetany") is handled by prefix queries: every query
word is cut to its stem-like prefix and matched with `prefix*`.

Every hit carries `source` (file name) and `section`, so the agent can cite
"[zdroj: podminky_mlekarna_vysocina.md › Dny závozu]".
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from pathlib import Path

DOCS_DIR = Path(os.environ.get("DOCS_DIR", Path(__file__).resolve().parents[1] / "data" / "docs"))

# Words that carry no meaning for retrieval (Czech, without diacritics).
STOPWORDS = {
    "a", "i", "k", "o", "s", "v", "z", "u", "do", "na", "po", "pro", "pri", "od", "za", "ze", "se",
    "je", "jsou", "byt", "by", "to", "ten", "ta", "co", "jak", "jaky", "jaka", "jake", "kdy", "kde",
    "ktery", "ktera", "ktere", "nebo", "ale", "pokud", "jeho", "jejich", "mit", "ma", "musi", "lze",
    "the", "of", "and",
}


def _strip(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn").lower()


def chunk_markdown(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split a markdown document into (title, [(section, content), ...]) by ## headings."""
    title = ""
    sections: list[tuple[str, str]] = []
    current, buf = "Úvod", []
    for line in text.splitlines():
        if line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        if line.startswith("## "):
            if "".join(buf).strip():
                sections.append((current, "\n".join(buf).strip()))
            current, buf = line[3:].strip(), []
            continue
        buf.append(line)
    if "".join(buf).strip():
        sections.append((current, "\n".join(buf).strip()))
    return title, sections


def _norm(text: str) -> str:
    return " ".join(_strip(text).split()).rstrip(" .")


def check_citations(conn: sqlite3.Connection, text: str) -> tuple[int, list[str]]:
    """Check every "[zdroj: file.md › section]" in the text against the index.

    Returns (number of valid citations, problems). It proves that the cited section
    exists, not that it supports the claim. Case, diacritics and spacing are ignored;
    one bracket may hold more citations separated by ";".
    """
    index: dict[str, list[str]] = {}
    for r in conn.execute("SELECT source, section FROM doc_chunks ORDER BY id"):
        index.setdefault(r["source"], []).append(r["section"])
    valid, problems = 0, []
    for bracket in re.findall(r"\[\s*zdroj\s*:\s*([^\]]+)\]", text, flags=re.IGNORECASE):
        for ref in filter(None, (p.strip() for p in bracket.split(";"))):
            source, _, section = (p.strip() for p in re.sub(r"^zdroj\s*:\s*", "", ref).replace(">", "›").partition("›"))
            if source not in index:
                problem = f"dokument '{source}' neexistuje (dokumenty: {', '.join(index)})"
            elif _norm(section) not in {_norm(s) for s in index[source]}:
                problem = f"{source} nemá sekci '{section}' (sekce: {' | '.join(index[source])})"
            else:
                valid += 1
                continue
            if problem not in problems:
                problems.append(problem)
    return valid, problems


def build_index(conn: sqlite3.Connection, docs_dir: Path | None = None) -> int:
    """(Re)build the full-text index from data/docs/*.md. Idempotent."""
    docs_dir = Path(docs_dir or DOCS_DIR)
    conn.execute("DELETE FROM doc_chunks")
    conn.execute("INSERT INTO doc_fts(doc_fts) VALUES ('delete-all')")
    count = 0
    for path in sorted(docs_dir.glob("*.md")):
        title, sections = chunk_markdown(path.read_text(encoding="utf-8"))
        for section, content in sections:
            cur = conn.execute(
                "INSERT INTO doc_chunks (source, title, section, content) VALUES (?,?,?,?)",
                (path.name, title or path.stem, section, content),
            )
            conn.execute(
                "INSERT INTO doc_fts (rowid, title, section, content) VALUES (?,?,?,?)",
                (cur.lastrowid, title or path.stem, section, content),
            )
            count += 1
    conn.commit()
    return count


def to_fts_query(query: str) -> str:
    """Turn free text into an FTS5 query: OR of word prefixes (crude Czech stemming)."""
    words = re.findall(r"\w+", _strip(query))
    terms = []
    for w in words:
        if w in STOPWORDS or len(w) < 3:
            continue
        stem = w[:6] if len(w) > 6 else (w[:-1] if len(w) > 4 else w)
        term = f'"{stem}"*'
        if term not in terms:
            terms.append(term)
    return " OR ".join(terms)


def search(conn: sqlite3.Connection, query: str, k: int = 4) -> list[dict]:
    fts = to_fts_query(query)
    if not fts:
        return []
    cur = conn.execute(
        """
        SELECT c.source, c.title, c.section, c.content, bm25(doc_fts, 2.0, 3.0, 1.0) AS score
        FROM doc_fts JOIN doc_chunks c ON c.id = doc_fts.rowid
        WHERE doc_fts MATCH ?
        ORDER BY score
        LIMIT ?
        """,
        (fts, k),
    )
    return [
        {
            "source": r["source"],
            "title": r["title"],
            "section": r["section"],
            "citation": f"[zdroj: {r['source']} › {r['section']}]",
            "content": r["content"],
            "score": round(-r["score"], 3),  # bm25() is "lower is better"; flip for readability
        }
        for r in cur.fetchall()
    ]
