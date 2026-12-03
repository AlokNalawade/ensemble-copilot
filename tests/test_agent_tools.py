from app.agent.tools import TOOL_SCHEMAS, run_tool


def test_tool_allowlist_is_read_only_and_bounded():
    names = {x["function"]["name"] for x in TOOL_SCHEMAS}
    assert names == {
        "search_ensemble_knowledge",
        "find_symbol_or_resource",
        "get_dependency_candidates",
        "get_call_graph",
        "get_compile_info",
        "read_indexed_lines",
        "query_platform_inventory",
        "trace_transaction",
        "get_business_process_map",
        "semantic_search_knowledge",
    }


def test_unknown_tool_is_rejected():
    res = run_tool("execute_shell", {"cmd": "whoami"})
    assert res == {"error": "Tool is not permitted"}
