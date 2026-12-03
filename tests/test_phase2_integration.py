import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.agent.tools import run_tool
from app.analysis.static_analysis import parse_clang_tidy_output
from app.config import settings
from app.db import init_db, read_indexed_lines
from app.main import (
    IndexRequest,
    StaticAnalysisRequest,
    analyze_static,
    app,
    call_graph,
    compile_units,
    graph,
    health,
    index,
    search,
    stats,
)


def _setup_workspace(tmp_path: Path, monkeypatch):
    ws = tmp_path / "workspace"
    inc = ws / "include"
    src = ws / "src"
    inc.mkdir(parents=True)
    src.mkdir(parents=True)

    (inc / "billing.h").write_text(
        "#ifndef BILLING_H\n"
        "#define BILLING_H\n"
        "typedef struct Invoice {\n"
        "    long id;\n"
        "    double subtotal;\n"
        "} Invoice;\n"
        "double apply_tax(double amount);\n"
        "double calculate_invoice(const Invoice *inv);\n"
        "#endif\n",
        encoding="utf-8",
    )

    (src / "tax.c").write_text(
        '#include "billing.h"\n'
        "static double round_cents(double v) {\n"
        "    return v;\n"
        "}\n"
        "double apply_tax(double amount) {\n"
        "    return round_cents(amount * 1.0825);\n"
        "}\n",
        encoding="utf-8",
    )

    (src / "billing.c").write_text(
        '#include "billing.h"\n'
        "static double round_cents(double v) {\n"
        "    return v + 0.005;\n"
        "}\n"
        "double calculate_invoice(const Invoice *inv) {\n"
        "    double taxed = apply_tax(inv->subtotal);\n"
        "    return round_cents(taxed);\n"
        "}\n",
        encoding="utf-8",
    )

    compile_cmds = [
        {
            "directory": str(ws),
            "command": "gcc -std=gnu11 -O2 -Wall -Iinclude -DBILLING_ENV=PROD -c src/billing.c -o build/billing.o",
            "file": "src/billing.c",
        },
        {
            "directory": str(ws),
            "arguments": ["clang", "-std=c11", "-I", "include", "-DTAX_MODE=EXADATA", "-c", "src/tax.c"],
            "file": "src/tax.c",
        },
    ]
    (ws / "compile_commands.json").write_text(json.dumps(compile_cmds, indent=2), encoding="utf-8")

    db_file = tmp_path / "test.sqlite3"
    monkeypatch.setattr(settings, "workspace_roots", str(ws))
    monkeypatch.setattr(settings, "database_path", str(db_file))
    init_db()
    return ws


def test_end_to_end_indexing_reindexing_compile_db_and_call_graph(tmp_path, monkeypatch):
    ws = _setup_workspace(tmp_path, monkeypatch)

    # 0. Health & OpenAPI routes registered
    assert health()["c_parser"] == "tree-sitter-c"
    paths = set(app.openapi()["paths"].keys())
    assert {"/index", "/compile-db", "/compile-units", "/search", "/graph", "/call-graph", "/analyze/static", "/stats"}.issubset(paths)

    # 1. Index entire workspace (including compile_commands.json)
    body = index(IndexRequest(path="."))
    assert body["indexed"] == 4
    assert body["compile_units_ingested"] == 2
    assert body["resolution"]["includes_resolved"] >= 2
    assert body["resolution"]["calls_resolved"] >= 3

    # 2. Re-index after editing a file (verifies FTS5 trigger update works with no error)
    billing_c = ws / "src" / "billing.c"
    billing_c.write_text(
        billing_c.read_text(encoding="utf-8") + "\n// billing-engine audit marker\n",
        encoding="utf-8",
    )
    body2 = index(IndexRequest(path="src/billing.c"))
    assert body2["indexed"] == 1

    # 3. Search with hyphenated / punctuation queries (verifies FTS5 query sanitization)
    s1 = search(q="billing-engine", kind=None, limit=10)
    assert len(s1["results"]) == 1
    assert s1["results"][0]["match_line"] >= 1

    s2 = search(q="inv->subtotal", kind=None, limit=10)
    assert len(s2["results"]) == 1

    # 4. Compile units inspection
    cu_res = compile_units(q="billing.c", limit=20)
    units = cu_res["compile_units"]
    assert len(units) == 1
    assert units[0]["c_standard"] == "gnu11"
    assert units[0]["defines"]["BILLING_ENV"] == "PROD"
    assert any(p.endswith("include") for p in units[0]["include_dirs"])

    # 5. Cross-file symbol resolution + static scoping
    cg = call_graph(symbol="apply_tax", direction="both", depth=2, limit=100)
    edges = cg["edges"]

    # calculate_invoice -> apply_tax resolved to src/tax.c
    cross_edge = next(
        e for e in edges if e["source"] == "calculate_invoice" and e["target"] == "apply_tax"
    )
    assert cross_edge["confidence"] == "resolved"
    assert cross_edge["target_path"].endswith("tax.c")
    assert cross_edge["line"] == 6

    # apply_tax -> round_cents resolved strictly to src/tax.c (NOT billing.c's static round_cents)
    static_edge = next(
        e for e in edges if e["source"] == "apply_tax" and e["target"] == "round_cents"
    )
    assert static_edge["confidence"] == "resolved"
    assert static_edge["target_path"].endswith("tax.c")

    # Nodes include signature, line numbers, and c_standard
    apply_node = next(
        n for n in cg["nodes"] if n["name"] == "apply_tax" and n["kind"] == "c_function"
    )
    assert apply_node["start_line"] == 5
    assert apply_node["c_standard"] == "c11"

    # 6. Graph filter by confidence & relation
    inc_graph = graph(limit=100, confidence="resolved", relation="includes")
    assert len(inc_graph["edges"]) == 2
    assert all(e["target_path"].endswith("billing.h") for e in inc_graph["edges"])

    # 7. Stats endpoint includes compile_units & confidence breakdown
    st = stats()
    assert st["documents"] == 3
    assert st["compile_units"] == 2
    assert st["edge_confidence"]["resolved"] >= 5

    # 8. Agent / MCP read-only tools end-to-end
    cg_tool = run_tool("get_call_graph", {"symbol": "calculate_invoice", "direction": "callees", "depth": 2})
    assert any(e["target"] == "apply_tax" for e in cg_tool["edges"])

    ci_tool = run_tool("get_compile_info", {"file_query": "tax.c"})
    assert ci_tool["compile_units"][0]["defines"]["TAX_MODE"] == "EXADATA"

    snippet = run_tool("read_indexed_lines", {"path": "billing.h", "start_line": 3, "end_line": 6})
    assert snippet["start_line"] == 3
    assert snippet["end_line"] == 6
    assert "typedef struct Invoice" in snippet["lines"][0]["text"]

    # Direct read_indexed_lines verification
    assert read_indexed_lines("nonexistent.c").get("error")


def test_static_analysis_guards_and_parser(tmp_path, monkeypatch):
    _setup_workspace(tmp_path, monkeypatch)

    # Reject path traversal
    with pytest.raises(HTTPException) as exc1:
        analyze_static(StaticAnalysisRequest(path="../outside.c"))
    assert exc1.value.status_code == 400

    # Reject non-C files
    with pytest.raises(HTTPException) as exc2:
        analyze_static(StaticAnalysisRequest(path="compile_commands.json"))
    assert exc2.value.status_code == 400

    # Parse sample clang-tidy diagnostics cleanly
    sample = (
        "C:/ws/src/billing.c:14:9: warning: Division by zero [clang-analyzer-core.DivideZero]\n"
        "C:/ws/src/billing.c:20:5: error: use of undeclared identifier 'x'\n"
    )
    findings = parse_clang_tidy_output(sample)
    assert len(findings) == 2
    assert findings[0]["line"] == 14
    assert findings[0]["check"] == "clang-analyzer-core.DivideZero"
    assert findings[1]["severity"] == "error"


def test_phase1_db_migrates_cleanly_and_mcp_server_loads(tmp_path, monkeypatch):
    import sqlite3
    import app.mcp_server as mcp_server

    db_file = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_file) as conn:
        conn.executescript(
            """
            CREATE TABLE documents (
                id INTEGER PRIMARY KEY,
                path TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                indexed_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE entities (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                source_path TEXT NOT NULL,
                UNIQUE(name, kind, source_path)
            );
            CREATE TABLE edges (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                relation TEXT NOT NULL,
                target TEXT NOT NULL,
                source_path TEXT NOT NULL,
                UNIQUE(source, relation, target, source_path)
            );
            """
        )

    monkeypatch.setattr(settings, "database_path", str(db_file))
    init_db()

    with sqlite3.connect(db_file) as conn:
        ent_cols = {r[1] for r in conn.execute("PRAGMA table_info(entities)").fetchall()}
        edge_cols = {r[1] for r in conn.execute("PRAGMA table_info(edges)").fetchall()}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    assert {"start_line", "end_line", "signature", "detail"}.issubset(ent_cols)
    assert {"line", "confidence", "target_path", "detail"}.issubset(edge_cols)
    assert "compile_units" in tables
    assert mcp_server.mcp.name == "Ensemble Copilot"

