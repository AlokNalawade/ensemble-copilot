import re
import sqlite3
from pathlib import Path
from typing import Any

from app.config import settings


def connect() -> sqlite3.Connection:
    db_path = Path(settings.database_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"] for row in rows}


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    if column not in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    with connect() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY,
                path TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                indexed_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS document_fts
                USING fts5(path, kind, content, content='documents', content_rowid='id');

            CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
                INSERT INTO document_fts(rowid, path, kind, content)
                VALUES (new.id, new.path, new.kind, new.content);
            END;

            CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
                INSERT INTO document_fts(document_fts, rowid, path, kind, content)
                VALUES('delete', old.id, old.path, old.kind, old.content);
            END;

            CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
                INSERT INTO document_fts(document_fts, rowid, path, kind, content)
                VALUES('delete', old.id, old.path, old.kind, old.content);
                INSERT INTO document_fts(rowid, path, kind, content)
                VALUES (new.id, new.path, new.kind, new.content);
            END;

            CREATE TABLE IF NOT EXISTS entities (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                source_path TEXT NOT NULL,
                start_line INTEGER DEFAULT 0,
                end_line INTEGER DEFAULT 0,
                signature TEXT DEFAULT '',
                detail TEXT DEFAULT '',
                UNIQUE(name, kind, source_path, start_line)
            );

            CREATE TABLE IF NOT EXISTS edges (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                relation TEXT NOT NULL,
                target TEXT NOT NULL,
                source_path TEXT NOT NULL,
                line INTEGER DEFAULT 0,
                confidence TEXT NOT NULL DEFAULT 'heuristic',
                target_path TEXT DEFAULT '',
                detail TEXT DEFAULT '',
                UNIQUE(source, relation, target, source_path, line)
            );

            CREATE TABLE IF NOT EXISTS compile_units (
                id INTEGER PRIMARY KEY,
                file_path TEXT NOT NULL UNIQUE,
                directory TEXT NOT NULL,
                compiler TEXT DEFAULT '',
                c_standard TEXT DEFAULT '',
                include_dirs TEXT NOT NULL DEFAULT '[]',
                defines TEXT NOT NULL DEFAULT '{}',
                flags TEXT NOT NULL DEFAULT '[]',
                command TEXT NOT NULL DEFAULT '',
                compile_db_path TEXT NOT NULL,
                indexed_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS inventory_items (
                id INTEGER PRIMARY KEY,
                platform TEXT NOT NULL,
                item_type TEXT NOT NULL,
                name TEXT NOT NULL,
                namespace_or_schema TEXT DEFAULT '',
                source_path TEXT NOT NULL,
                start_line INTEGER DEFAULT 0,
                attributes TEXT NOT NULL DEFAULT '{}',
                UNIQUE(platform, item_type, name, namespace_or_schema, source_path)
            );

            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY,
                document_path TEXT NOT NULL,
                kind TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                symbol_hint TEXT DEFAULT '',
                content TEXT NOT NULL,
                embedding TEXT DEFAULT '',
                embedding_model TEXT DEFAULT '',
                UNIQUE(document_path, chunk_index)
            );
            """
        )

        # Idempotent migrations for databases created with the Phase 1 schema.
        _ensure_column(c, "entities", "start_line", "INTEGER DEFAULT 0")
        _ensure_column(c, "entities", "end_line", "INTEGER DEFAULT 0")
        _ensure_column(c, "entities", "signature", "TEXT DEFAULT ''")
        _ensure_column(c, "entities", "detail", "TEXT DEFAULT ''")

        _ensure_column(c, "edges", "line", "INTEGER DEFAULT 0")
        _ensure_column(c, "edges", "confidence", "TEXT NOT NULL DEFAULT 'heuristic'")
        _ensure_column(c, "edges", "target_path", "TEXT DEFAULT ''")
        _ensure_column(c, "edges", "detail", "TEXT DEFAULT ''")

        c.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_entities_name ON entities(name);
            CREATE INDEX IF NOT EXISTS idx_entities_kind ON entities(kind);
            CREATE INDEX IF NOT EXISTS idx_entities_source_path ON entities(source_path);
            CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source);
            CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target);
            CREATE INDEX IF NOT EXISTS idx_edges_relation ON edges(relation);
            CREATE INDEX IF NOT EXISTS idx_edges_source_path ON edges(source_path);
            CREATE INDEX IF NOT EXISTS idx_inventory_platform ON inventory_items(platform);
            CREATE INDEX IF NOT EXISTS idx_inventory_type ON inventory_items(item_type);
            CREATE INDEX IF NOT EXISTS idx_inventory_name ON inventory_items(name);
            CREATE INDEX IF NOT EXISTS idx_inventory_source ON inventory_items(source_path);
            CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(document_path);
            CREATE INDEX IF NOT EXISTS idx_chunks_kind ON chunks(kind);
            """
        )


def _quote_fts_query(raw_query: str) -> str:
    tokens = [tok.strip('"\'') for tok in re.findall(r'"[^"]+"|\S+', raw_query)]
    cleaned = [tok.replace('"', '""') for tok in tokens if tok]
    if not cleaned:
        return ""
    return " ".join(f'"{tok}"' for tok in cleaned)


def _first_matching_line(content: str, raw_query: str) -> int | None:
    terms = [
        t.lower()
        for t in re.findall(r"[A-Za-z0-9_./:-]{2,}", raw_query)
        if t.upper() not in {"AND", "OR", "NOT", "NEAR"}
    ]
    if not terms:
        return None
    for idx, line in enumerate(content.splitlines(), start=1):
        lower = line.lower()
        if any(term in lower for term in terms):
            return idx
    return None


def search_documents(
    query: str,
    limit: int = 10,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    q = query.strip()
    if not q:
        return []

    sql = (
        "SELECT d.path, d.kind, d.content, "
        "snippet(document_fts, 2, '[', ']', '…', 16) AS excerpt "
        "FROM document_fts "
        "JOIN documents d ON d.id = document_fts.rowid "
        "WHERE document_fts MATCH ?"
    )
    params: list[Any] = [q]
    if kind:
        sql += " AND d.kind = ?"
        params.append(kind)
    sql += " ORDER BY bm25(document_fts) LIMIT ?"
    params.append(limit)

    with connect() as c:
        try:
            rows = c.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            safe_q = _quote_fts_query(q)
            if not safe_q:
                return []
            params[0] = safe_q
            try:
                rows = c.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return []

    results: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {
            "path": row["path"],
            "kind": row["kind"],
            "excerpt": row["excerpt"],
        }
        line_no = _first_matching_line(row["content"], q)
        if line_no is not None:
            item["match_line"] = line_no
        results.append(item)
    return results


def read_indexed_lines(
    path: str,
    start_line: int = 1,
    end_line: int = 80,
) -> dict[str, Any]:
    """Read a bounded line range strictly from the indexed SQLite documents table."""
    start = max(1, int(start_line))
    end = max(start, min(int(end_line), start + 149))
    with connect() as c:
        row = c.execute(
            "SELECT path, kind, content FROM documents WHERE path = ?",
            (path,),
        ).fetchone()
        if row is None:
            # Allow matching by suffix/filename when unambiguous
            matches = c.execute(
                "SELECT path, kind, content FROM documents WHERE path LIKE ? LIMIT 5",
                (f"%{path}",),
            ).fetchall()
            if len(matches) == 1:
                row = matches[0]
            elif len(matches) > 1:
                return {
                    "error": "Multiple indexed documents matched; specify a more exact path.",
                    "candidates": [m["path"] for m in matches],
                }
            else:
                return {"error": f"Document not found in index: {path}"}

    lines = row["content"].splitlines()
    total_lines = len(lines)
    slice_end = min(end, total_lines)
    numbered = [
        {"line": i, "text": lines[i - 1]}
        for i in range(start, slice_end + 1)
    ]
    return {
        "path": row["path"],
        "kind": row["kind"],
        "start_line": start,
        "end_line": slice_end,
        "total_lines": total_lines,
        "lines": numbered,
    }


def query_inventory(
    platform: str | None = None,
    item_type: str | None = None,
    query: str = "",
    limit: int = 50,
) -> list[dict[str, Any]]:
    import json

    sql = (
        "SELECT platform, item_type, name, namespace_or_schema, source_path, start_line, attributes "
        "FROM inventory_items WHERE 1=1"
    )
    params: list[Any] = []
    if platform:
        sql += " AND lower(platform) = ?"
        params.append(platform.strip().lower())
    if item_type:
        sql += " AND lower(item_type) = ?"
        params.append(item_type.strip().lower())
    q = query.strip()
    if q:
        sql += " AND (name LIKE ? OR namespace_or_schema LIKE ? OR attributes LIKE ? OR source_path LIKE ?)"
        like = f"%{q}%"
        params.extend([like, like, like, like])
    sql += " ORDER BY platform, item_type, name LIMIT ?"
    params.append(max(1, min(int(limit), 200)))

    with connect() as c:
        rows = c.execute(sql, params).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        try:
            attrs = json.loads(r["attributes"] or "{}")
        except json.JSONDecodeError:
            attrs = {}
        items.append(
            {
                "platform": r["platform"],
                "item_type": r["item_type"],
                "name": r["name"],
                "namespace_or_schema": r["namespace_or_schema"],
                "source_path": r["source_path"],
                "start_line": r["start_line"],
                "attributes": attrs,
            }
        )
    return items
