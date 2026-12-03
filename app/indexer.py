import sqlite3
from pathlib import Path
from typing import Any

from app.analysis.compile_db import ingest_compile_db_file
from app.analysis.extract import SKIP_DIRS, classify, extract_rich
from app.analysis.resolver import resolve_symbols
from app.config import settings
from app.db import connect
from app.rag import chunk_document
from app.security import resolve_approved_path


def _index_target_into_conn(target: Path, conn: sqlite3.Connection) -> tuple[int, int, int, int]:
    candidates = (
        [target]
        if target.is_file()
        else [
            p
            for p in target.rglob("*")
            if p.is_file() and not any(part in SKIP_DIRS for part in p.parts)
        ]
    )

    indexed, skipped, compile_units_ingested, inventory_count = 0, 0, 0, 0
    for p in candidates:
        kind = classify(p)
        try:
            if not kind or p.stat().st_size > settings.max_file_bytes:
                skipped += 1
                continue

            if kind == "compile_db":
                summary = ingest_compile_db_file(p, conn=conn)
                compile_units_ingested += summary["units_ingested"]
                indexed += 1
                continue

            content = p.read_text(encoding="utf-8", errors="replace")
            rel = str(p.resolve())

            # FTS5 triggers keep document_fts automatically synchronized on insert/update.
            conn.execute(
                "INSERT INTO documents(path, kind, content) VALUES(?, ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET "
                "kind=excluded.kind, content=excluded.content, indexed_at=CURRENT_TIMESTAMP",
                (rel, kind, content),
            )

            rich = extract_rich(content, kind, rel)
            conn.execute("DELETE FROM entities WHERE source_path=?", (rel,))
            conn.execute("DELETE FROM edges WHERE source_path=?", (rel,))
            conn.execute("DELETE FROM inventory_items WHERE source_path=?", (rel,))
            conn.execute("DELETE FROM chunks WHERE document_path=?", (rel,))

            conn.executemany(
                "INSERT OR IGNORE INTO entities"
                "(name, kind, source_path, start_line, end_line, signature, detail) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        e.name,
                        e.kind,
                        e.source_path,
                        e.start_line,
                        e.end_line,
                        e.signature,
                        e.detail,
                    )
                    for e in rich.entities
                ],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO edges"
                "(source, relation, target, source_path, line, confidence, target_path, detail) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        ed.source,
                        ed.relation,
                        ed.target,
                        ed.source_path,
                        ed.line,
                        ed.confidence,
                        ed.target_path,
                        ed.detail,
                    )
                    for ed in rich.edges
                ],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO inventory_items"
                "(platform, item_type, name, namespace_or_schema, source_path, start_line, attributes) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        inv.platform,
                        inv.item_type,
                        inv.name,
                        inv.namespace_or_schema,
                        inv.source_path,
                        inv.start_line,
                        inv.attributes,
                    )
                    for inv in rich.inventory_items
                ],
            )
            inventory_count += len(rich.inventory_items)

            doc_chunks = chunk_document(rel, kind, content, entities=rich.entities)
            conn.executemany(
                "INSERT OR IGNORE INTO chunks"
                "(document_path, kind, chunk_index, start_line, end_line, symbol_hint, content) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                doc_chunks,
            )
            indexed += 1
        except (OSError, UnicodeError, ValueError):
            skipped += 1

    return indexed, skipped, compile_units_ingested, inventory_count


def index_path(relative_path: str) -> dict[str, Any]:
    target = resolve_approved_path(relative_path)
    if not target.exists():
        raise FileNotFoundError(relative_path)

    with connect() as conn:
        indexed, skipped, compile_units_ingested, inventory_items = _index_target_into_conn(target, conn)
        resolution = resolve_symbols(conn=conn)

    return {
        "indexed": indexed,
        "skipped": skipped,
        "compile_units_ingested": compile_units_ingested,
        "inventory_items_indexed": inventory_items,
        "resolution": resolution,
    }


def index_all_roots() -> dict[str, Any]:
    """Index every existing directory listed in WORKSPACE_ROOTS and resolve cross-root symbols."""
    roots = settings.roots()
    total_indexed, total_skipped, total_units, total_inv = 0, 0, 0, 0
    indexed_roots: list[str] = []
    missing_roots: list[str] = []

    with connect() as conn:
        for root in roots:
            if not root.exists():
                missing_roots.append(str(root))
                continue
            i, s, u, inv = _index_target_into_conn(root, conn)
            total_indexed += i
            total_skipped += s
            total_units += u
            total_inv += inv
            indexed_roots.append(str(root))
        resolution = resolve_symbols(conn=conn)

    return {
        "roots_indexed": indexed_roots,
        "roots_missing": missing_roots,
        "indexed": total_indexed,
        "skipped": total_skipped,
        "compile_units_ingested": total_units,
        "inventory_items_indexed": total_inv,
        "resolution": resolution,
    }


def index_compile_db(relative_path: str) -> dict[str, Any]:
    """Explicitly ingest a compile_commands.json file under an approved root and re-resolve symbols."""
    target = resolve_approved_path(relative_path)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(relative_path)
    with connect() as conn:
        summary = ingest_compile_db_file(target, conn=conn)
        resolution = resolve_symbols(conn=conn)
    summary["resolution"] = resolution
    return summary
