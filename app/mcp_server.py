"""MCP stdio bridge for Continue. Exposes only read-only Ensemble Copilot tools."""
import json
from mcp.server.fastmcp import FastMCP
from app.agent.tools import run_tool

mcp = FastMCP("Ensemble Copilot")


@mcp.tool()
def search_ensemble_knowledge(query: str, kind: str = "", limit: int = 8) -> str:
    """Search approved, locally indexed C, Pro*C, SQL, GKE, VM, Pub/Sub and documentation files."""
    args = {"query": query, "limit": limit}
    if kind:
        args["kind"] = kind
    return json.dumps(run_tool("search_ensemble_knowledge", args), ensure_ascii=False)


@mcp.tool()
def find_symbol_or_resource(name: str, kind: str = "", limit: int = 10) -> str:
    """Find indexed C functions/types/macros, Oracle objects, Pub/Sub resources, Kubernetes resources and container images."""
    args = {"name": name, "limit": limit}
    if kind:
        args["kind"] = kind
    return json.dumps(run_tool("find_symbol_or_resource", args), ensure_ascii=False)


@mcp.tool()
def get_dependency_candidates(name: str, limit: int = 20) -> str:
    """Find AST, resolved, or heuristic dependency edges involving a symbol or resource."""
    return json.dumps(run_tool("get_dependency_candidates", {"name": name, "limit": limit}), ensure_ascii=False)


@mcp.tool()
def get_call_graph(symbol: str, direction: str = "both", depth: int = 2, limit: int = 50) -> str:
    """Traverse AST and cross-file resolved C call graph (callers and/or callees) for a function."""
    return json.dumps(
        run_tool("get_call_graph", {"symbol": symbol, "direction": direction, "depth": depth, "limit": limit}),
        ensure_ascii=False,
    )


@mcp.tool()
def get_compile_info(file_query: str = "", limit: int = 10) -> str:
    """Inspect compile_commands.json metadata (C standard, include paths, defines, flags) for indexed C files."""
    return json.dumps(run_tool("get_compile_info", {"file_query": file_query, "limit": limit}), ensure_ascii=False)


@mcp.tool()
def read_indexed_lines(path: str, start_line: int = 1, end_line: int = 60) -> str:
    """Read a bounded line range from an already-indexed document in SQLite for exact citations."""
    return json.dumps(
        run_tool("read_indexed_lines", {"path": path, "start_line": start_line, "end_line": end_line}),
        ensure_ascii=False,
    )


@mcp.tool()
def query_platform_inventory(platform: str = "", item_type: str = "", query: str = "", limit: int = 20) -> str:
    """Query offline GKE, VM/systemd/cron, Pub/Sub, and Oracle Exadata platform inventory items."""
    args: dict = {"query": query, "limit": limit}
    if platform:
        args["platform"] = platform
    if item_type:
        args["item_type"] = item_type
    return json.dumps(run_tool("query_platform_inventory", args), ensure_ascii=False)


@mcp.tool()
def trace_transaction(start: str, direction: str = "both", max_hops: int = 4, limit: int = 80) -> str:
    """Trace an evidence-backed transaction flow across GKE, VM, C/Pro*C, Pub/Sub, and Oracle Exadata."""
    return json.dumps(
        run_tool("trace_transaction", {"start": start, "direction": direction, "max_hops": max_hops, "limit": limit}),
        ensure_ascii=False,
    )


@mcp.tool()
def get_business_process_map(query: str = "", limit: int = 40) -> str:
    """Build a billing/AR business-process map across workloads, code, Pub/Sub, and Oracle with a Mermaid flowchart."""
    return json.dumps(run_tool("get_business_process_map", {"query": query, "limit": limit}), ensure_ascii=False)


@mcp.tool()
def semantic_search_knowledge(query: str, kind: str = "", limit: int = 8) -> str:
    """Run local hybrid FTS5 + Ollama vector search with RRF reranking and path:start-end citations."""
    args: dict = {"query": query, "limit": limit}
    if kind:
        args["kind"] = kind
    return json.dumps(run_tool("semantic_search_knowledge", args), ensure_ascii=False)


if __name__ == "__main__":
    mcp.run(transport="stdio")
