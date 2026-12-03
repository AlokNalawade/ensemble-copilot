"""Local CLI for indexing approved workspaces and querying Ensemble Copilot without starting uvicorn."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from app.analysis.compile_db import query_compile_units
from app.analysis.resolver import get_call_graph
from app.analysis.tracer import build_process_map, trace_transaction
from app.db import connect, init_db, query_inventory, search_documents
from app.indexer import index_all_roots, index_compile_db, index_path
from app.rag import build_embeddings, hybrid_search
from app.security import ensure_loopback


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Ensemble Copilot local-only CLI (indexing, search, call graph, compile units).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_idx = sub.add_parser("index", help="Index a path relative to WORKSPACE_ROOTS, or --all roots.")
    p_idx.add_argument("path", nargs="?", default=".", help="Relative path inside an approved workspace root (default: '.')")
    p_idx.add_argument("--all", action="store_true", dest="all_roots", help="Index every configured directory in WORKSPACE_ROOTS")

    p_cdb = sub.add_parser("compile-db", help="Ingest a compile_commands.json file relative to WORKSPACE_ROOTS.")
    p_cdb.add_argument("path", help="Relative path to compile_commands.json")

    p_search = sub.add_parser("search", help="Full-text search across indexed documents.")
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--kind", default=None, help="Optional file kind filter (e.g. c_source, c_header, proc_c, sql, yaml)")
    p_search.add_argument("--limit", type=int, default=10, help="Max results (default: 10)")

    p_cg = sub.add_parser("call-graph", help="Inspect AST/resolved callers and callees for a C symbol.")
    p_cg.add_argument("symbol", help="Function symbol name")
    p_cg.add_argument("--direction", choices=("callers", "callees", "both"), default="both")
    p_cg.add_argument("--depth", type=int, default=2)
    p_cg.add_argument("--limit", type=int, default=100)

    p_cu = sub.add_parser("compile-units", help="List ingested compile_commands.json units.")
    p_cu.add_argument("query", nargs="?", default="", help="Optional filename/path substring")
    p_cu.add_argument("--limit", type=int, default=20)

    p_inv = sub.add_parser("inventory", help="Query offline platform inventory (GKE, VM, Pub/Sub, Oracle, Java, Tuxedo, WebLogic, COBOL).")
    p_inv.add_argument("query", nargs="?", default="", help="Optional search substring")
    p_inv.add_argument("--platform", choices=("gke", "vm", "pubsub", "oracle", "java", "tuxedo", "weblogic", "cobol"), default=None)
    p_inv.add_argument("--type", dest="item_type", default=None, help="Optional item type")
    p_inv.add_argument("--limit", type=int, default=50)

    p_hs = sub.add_parser("hybrid-search", help="Run Phase 5 hybrid FTS5 + local Ollama vector search with line citations.")
    p_hs.add_argument("query", help="Natural language or symbol query")
    p_hs.add_argument("--kind", default=None)
    p_hs.add_argument("--limit", type=int, default=8)
    p_hs.add_argument("--no-embeddings", action="store_true", help="Skip vector scoring and use lexical chunk reranking only")

    p_emb = sub.add_parser("embed", help="Generate local Ollama embeddings for indexed chunks (loopback only).")
    p_emb.add_argument("--batch-size", type=int, default=16)
    p_emb.add_argument("--force", action="store_true", help="Re-embed all chunks")

    p_tr = sub.add_parser("trace", help="Trace a cross-layer transaction flow across GKE, VM, C/Pro*C, Pub/Sub, and Oracle.")
    p_tr.add_argument("start", help="Starting symbol or resource name")
    p_tr.add_argument("--direction", choices=("downstream", "upstream", "both"), default="both")
    p_tr.add_argument("--hops", type=int, default=4)
    p_tr.add_argument("--limit", type=int, default=120)

    p_pm = sub.add_parser("process-map", help="Build a billing/AR cross-layer business-process map (with Mermaid diagram).")
    p_pm.add_argument("query", nargs="?", default="", help="Optional domain filter (e.g. invoice, ar, rating)")
    p_pm.add_argument("--limit", type=int, default=80)

    sub.add_parser("stats", help="Show SQLite index statistics and edge confidence breakdown.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    ensure_loopback()
    init_db()

    try:
        if args.command == "index":
            result = index_all_roots() if args.all_roots else index_path(args.path)
            _print_json(result)
            return 0

        if args.command == "compile-db":
            _print_json(index_compile_db(args.path))
            return 0

        if args.command == "search":
            _print_json({"results": search_documents(args.query, limit=args.limit, kind=args.kind)})
            return 0

        if args.command == "call-graph":
            _print_json(
                get_call_graph(
                    symbol=args.symbol,
                    direction=args.direction,
                    depth=args.depth,
                    limit=args.limit,
                )
            )
            return 0

        if args.command == "compile-units":
            _print_json({"compile_units": query_compile_units(file_query=args.query, limit=args.limit)})
            return 0

        if args.command == "inventory":
            _print_json(
                {
                    "items": query_inventory(
                        platform=args.platform,
                        item_type=args.item_type,
                        query=args.query,
                        limit=args.limit,
                    )
                }
            )
            return 0

        if args.command == "trace":
            _print_json(
                trace_transaction(
                    start=args.start,
                    direction=args.direction,
                    max_hops=args.hops,
                    limit=args.limit,
                )
            )
            return 0

        if args.command == "process-map":
            _print_json(build_process_map(query=args.query, limit=args.limit))
            return 0

        if args.command == "hybrid-search":
            _print_json(
                hybrid_search(
                    query=args.query,
                    limit=args.limit,
                    kind=args.kind,
                    use_embeddings=not args.no_embeddings,
                )
            )
            return 0

        if args.command == "embed":
            _print_json(build_embeddings(batch_size=args.batch_size, force=args.force))
            return 0

        if args.command == "stats":
            with connect() as c:
                docs = c.execute("SELECT COUNT(*) n FROM documents").fetchone()["n"]
                ents = c.execute("SELECT COUNT(*) n FROM entities").fetchone()["n"]
                edges = c.execute("SELECT COUNT(*) n FROM edges").fetchone()["n"]
                units = c.execute("SELECT COUNT(*) n FROM compile_units").fetchone()["n"]
                chunks_total = c.execute("SELECT COUNT(*) n FROM chunks").fetchone()["n"]
                chunks_emb = c.execute("SELECT COUNT(*) n FROM chunks WHERE embedding != ''").fetchone()["n"]
                inv_total = c.execute("SELECT COUNT(*) n FROM inventory_items").fetchone()["n"]
                conf = c.execute("SELECT confidence, COUNT(*) n FROM edges GROUP BY confidence").fetchall()
                inv_by_plat = c.execute("SELECT platform, COUNT(*) n FROM inventory_items GROUP BY platform").fetchall()
            _print_json(
                {
                    "documents": docs,
                    "entities": ents,
                    "edges": edges,
                    "compile_units": units,
                    "chunks": chunks_total,
                    "embedded_chunks": chunks_emb,
                    "inventory_items": inv_total,
                    "inventory_by_platform": {r["platform"]: r["n"] for r in inv_by_plat},
                    "edge_confidence": {r["confidence"]: r["n"] for r in conf},
                }
            )
            return 0
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
