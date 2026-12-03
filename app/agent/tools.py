from app.analysis.compile_db import query_compile_units
from app.analysis.resolver import get_call_graph
from app.analysis.tracer import build_process_map, trace_transaction
from app.db import connect, query_inventory, read_indexed_lines, search_documents
from app.rag import hybrid_search

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "search_ensemble_knowledge",
            "description": "Search indexed, approved local C, Pro*C, SQL, GKE, VM, Pub/Sub and documentation files. Returns source paths, excerpts, and approximate matching line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search terms or an FTS5 query"},
                    "kind": {"type": "string", "description": "Optional file kind filter (e.g. c_source, c_header, proc_c, sql, yaml)"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_symbol_or_resource",
            "description": "Find indexed C functions, prototypes, structs, typedefs, macros, Oracle objects, Pub/Sub resources, Kubernetes resources and container images by name, with exact line numbers and signatures.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "kind": {"type": "string", "description": "Optional entity kind filter (e.g. c_function, c_prototype, struct, typedef, c_macro, oracle_object)"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_dependency_candidates",
            "description": "Return AST-extracted, resolved, or heuristic dependency edges where a symbol or resource is the source or target, including line numbers and confidence.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_call_graph",
            "description": "Traverse the AST and resolved C call graph upstream (callers) and/or downstream (callees) for a function symbol, returning node locations, signatures, C standard, and call lines.",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "C function name"},
                    "direction": {"type": "string", "enum": ["callers", "callees", "both"]},
                    "depth": {"type": "integer", "minimum": 1, "maximum": 5},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_compile_info",
            "description": "Inspect compile_commands.json metadata (C language standard, include directories, preprocessor defines, compiler flags) for indexed C files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_query": {"type": "string", "description": "Filename or path substring (leave empty to list units)"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_indexed_lines",
            "description": "Read a bounded line range (up to 150 lines) from an already-indexed document in the local SQLite database for exact line-level citations.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Indexed file path or unique filename suffix"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_platform_inventory",
            "description": "Query structured offline platform inventory items across GKE, VMs, Pub/Sub, Oracle Exadata, Java (Maven/Gradle/Spring), Tuxedo (UBB/DMCONFIG/FML), WebLogic (config/JDBC/JMS/WTC), and COBOL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "enum": ["gke", "vm", "pubsub", "oracle", "java", "tuxedo", "weblogic", "cobol"]},
                    "item_type": {"type": "string", "description": "Optional item type filter (e.g. Deployment, systemd_service, pubsub_subscription, oracle_package_body, explain_plan)"},
                    "query": {"type": "string", "description": "Optional substring filter across name, namespace/schema, and attributes"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "trace_transaction",
            "description": "Trace an evidence-backed end-to-end flow across GKE, VMs, C/Pro*C code, Pub/Sub topics/subscriptions, and Oracle tables/routines. Returns layered nodes, path:line evidence, confidence counts, and explicit gaps.",
            "parameters": {
                "type": "object",
                "properties": {
                    "start": {"type": "string", "description": "Starting C function, module, GKE workload, VM service, Pub/Sub topic/subscription, or Oracle object"},
                    "direction": {"type": "string", "enum": ["downstream", "upstream", "both"]},
                    "max_hops": {"type": "integer", "minimum": 1, "maximum": 6},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 150},
                },
                "required": ["start"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_business_process_map",
            "description": "Build a cross-layer billing and AR business-process map showing entry workloads, C code modules, Pub/Sub messaging topology, Oracle data/explain-plan alerts, and a Mermaid flowchart.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Optional domain filter (e.g. invoice, ar, rating)"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 80},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "semantic_search_knowledge",
            "description": "Run local hybrid FTS5 + Ollama vector search with RRF reranking across indexed code and platform configs. Returns chunk-level excerpts with exact path:start-end citations.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language question or technical query"},
                    "kind": {"type": "string", "description": "Optional file kind filter"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
        },
    },
]


def run_tool(name: str, arguments: dict):
    # Strict allowlist: read-only SQLite queries only. No shell, filesystem writes, DB writes, cloud or Oracle execution.
    if name == "search_ensemble_knowledge":
        query = str(arguments.get("query", "")).strip()
        kind = arguments.get("kind")
        kind_str = str(kind).strip() if kind else None
        limit = max(1, min(int(arguments.get("limit", 8)), 20))
        if not query:
            return {"error": "query is required"}
        return {"results": search_documents(query=query, limit=limit, kind=kind_str)}

    if name == "find_symbol_or_resource":
        term = str(arguments.get("name", "")).strip()
        kind = arguments.get("kind")
        limit = max(1, min(int(arguments.get("limit", 10)), 30))
        if not term:
            return {"error": "name is required"}
        sql = (
            "SELECT name, kind, source_path, start_line, end_line, signature, detail "
            "FROM entities WHERE name LIKE ?"
        )
        params: list = [f"%{term}%"]
        if kind:
            sql += " AND kind = ?"
            params.append(str(kind).strip())
        sql += " ORDER BY CASE WHEN name = ? THEN 0 ELSE 1 END, name LIMIT ?"
        params.extend([term, limit])
        with connect() as c:
            rows = c.execute(sql, params).fetchall()
        return {"matches": [dict(r) for r in rows]}

    if name == "get_dependency_candidates":
        term = str(arguments.get("name", "")).strip()
        limit = max(1, min(int(arguments.get("limit", 20)), 50))
        if not term:
            return {"error": "name is required"}
        with connect() as c:
            rows = c.execute(
                "SELECT source, relation, target, source_path, line, confidence, target_path, detail "
                "FROM edges WHERE source LIKE ? OR target LIKE ? LIMIT ?",
                (f"%{term}%", f"%{term}%", limit),
            ).fetchall()
        return {
            "edges": [dict(r) for r in rows],
            "note": "Check edge confidence ('resolved', 'ast', 'ambiguous', or 'heuristic') before treating edges as runtime flow.",
        }

    if name == "get_call_graph":
        symbol = str(arguments.get("symbol", "")).strip()
        direction = str(arguments.get("direction", "both")).strip()
        depth = int(arguments.get("depth", 2))
        limit = max(1, min(int(arguments.get("limit", 50)), 100))
        return get_call_graph(symbol=symbol, direction=direction, depth=depth, limit=limit)

    if name == "get_compile_info":
        file_query = str(arguments.get("file_query", "")).strip()
        limit = max(1, min(int(arguments.get("limit", 10)), 30))
        return {"compile_units": query_compile_units(file_query=file_query, limit=limit)}

    if name == "read_indexed_lines":
        path = str(arguments.get("path", "")).strip()
        if not path:
            return {"error": "path is required"}
        start_line = int(arguments.get("start_line", 1))
        end_line = int(arguments.get("end_line", start_line + 59))
        return read_indexed_lines(path=path, start_line=start_line, end_line=end_line)

    if name == "query_platform_inventory":
        platform = arguments.get("platform")
        item_type = arguments.get("item_type")
        query = str(arguments.get("query", "")).strip()
        limit = max(1, min(int(arguments.get("limit", 20)), 50))
        return {
            "items": query_inventory(
                platform=str(platform).strip() if platform else None,
                item_type=str(item_type).strip() if item_type else None,
                query=query,
                limit=limit,
            )
        }

    if name == "trace_transaction":
        start = str(arguments.get("start", "")).strip()
        direction = str(arguments.get("direction", "both")).strip()
        max_hops = int(arguments.get("max_hops", 4))
        limit = max(1, min(int(arguments.get("limit", 80)), 150))
        return trace_transaction(start=start, direction=direction, max_hops=max_hops, limit=limit)

    if name == "get_business_process_map":
        query = str(arguments.get("query", "")).strip()
        limit = max(1, min(int(arguments.get("limit", 40)), 80))
        return build_process_map(query=query, limit=limit)

    if name == "semantic_search_knowledge":
        query = str(arguments.get("query", "")).strip()
        if not query:
            return {"error": "query is required"}
        kind = arguments.get("kind")
        limit = max(1, min(int(arguments.get("limit", 8)), 20))
        return hybrid_search(query=query, limit=limit, kind=str(kind).strip() if kind else None)

    return {"error": "Tool is not permitted"}
