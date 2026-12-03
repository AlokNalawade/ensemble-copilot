"""Tree-sitter based C AST analyzer with Pro*C embedded SQL support."""
from __future__ import annotations

import json
import re
from pathlib import Path

import tree_sitter
import tree_sitter_c

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult

_C_LANGUAGE = tree_sitter.Language(tree_sitter_c.language())

_STORAGE_CLASSES = {"static", "extern", "inline", "register", "auto", "_Thread_local"}
_BUILTIN_TYPES = {
    "size_t", "ssize_t", "ptrdiff_t", "intptr_t", "uintptr_t",
    "int8_t", "int16_t", "int32_t", "int64_t",
    "uint8_t", "uint16_t", "uint32_t", "uint64_t",
    "bool", "FILE", "time_t", "off_t", "pid_t", "uid_t", "gid_t",
}

_EXEC_SQL_RE = re.compile(r"\bEXEC\s+SQL\b(.*?);", re.IGNORECASE | re.DOTALL)
_SQL_READ_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+([A-Za-z][A-Za-z0-9_$#.]*)",
    re.IGNORECASE,
)
_SQL_WRITE_RE = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+([A-Za-z][A-Za-z0-9_$#.]*)",
    re.IGNORECASE,
)
_SQL_CALL_RE = re.compile(
    r"\b(?:CALL|EXECUTE)\s+([A-Za-z][A-Za-z0-9_$#.]*)",
    re.IGNORECASE,
)
_INLINE_SQL_HINT_RE = re.compile(
    r"\b(?:SELECT\b.+\bFROM\b|INSERT\s+INTO\b|UPDATE\b.+\bSET\b|DELETE\s+FROM\b|MERGE\s+INTO\b|BEGIN\b.+\bEND\b|CALL\s+[A-Za-z])",
    re.IGNORECASE | re.DOTALL,
)
_PUBSUB_RESOURCE_RE = re.compile(
    r"\b(projects/[^/\s\"']+/topics/[\w.-]+|projects/[^/\s\"']+/subscriptions/[\w.-]+)\b",
    re.IGNORECASE,
)
_SQL_STOPWORDS = {
    "DUAL", "SELECT", "FROM", "WHERE", "SET", "VALUES", "INTO", "AS", "AND", "OR",
    "THE", "THIS", "THAT", "TABLE", "INDEX", "VIEW", "NULL", "TRUE", "FALSE",
}


def _node_text(source_bytes: bytes, node: tree_sitter.Node) -> str:
    return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _compact_ws(text: str, max_len: int = 240) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) > max_len:
        return compact[: max_len - 1] + "…"
    return compact


def _extract_identifier_from_declarator(node: tree_sitter.Node | None, source_bytes: bytes) -> str | None:
    """Recursively unwrap C declarators to find the declared identifier name."""
    if node is None:
        return None
    if node.type in ("identifier", "type_identifier", "field_identifier"):
        return _node_text(source_bytes, node)
    # Declarator wrappers: pointer_declarator, function_declarator, array_declarator,
    # parenthesized_declarator, init_declarator, attributed_declarator
    inner = node.child_by_field_name("declarator")
    if inner is not None:
        return _extract_identifier_from_declarator(inner, source_bytes)
    for child in node.named_children:
        if child.type in (
            "identifier",
            "type_identifier",
            "pointer_declarator",
            "function_declarator",
            "array_declarator",
            "parenthesized_declarator",
            "init_declarator",
        ):
            found = _extract_identifier_from_declarator(child, source_bytes)
            if found:
                return found
    return None


def _has_function_declarator(node: tree_sitter.Node | None) -> bool:
    if node is None:
        return False
    if node.type == "function_declarator":
        return True
    inner = node.child_by_field_name("declarator")
    if inner is not None and _has_function_declarator(inner):
        return True
    for child in node.named_children:
        if child.type in ("function_declarator", "pointer_declarator", "parenthesized_declarator"):
            if _has_function_declarator(child):
                return True
    return False


def _storage_classes(node: tree_sitter.Node, source_bytes: bytes) -> list[str]:
    found: list[str] = []
    for child in node.children:
        if child.type == "storage_class_specifier":
            txt = _node_text(source_bytes, child).strip()
            if txt in _STORAGE_CLASSES:
                found.append(txt)
        elif child.type == "type_qualifier":
            pass
    return found


def _walk(node: tree_sitter.Node):
    yield node
    for child in node.children:
        yield from _walk(child)


def _preprocess_proc_sql(content: str) -> tuple[str, list[tuple[int, str]]]:
    """Replace EXEC SQL ...; blocks with line-preserving comments while capturing SQL snippets."""
    sql_blocks: list[tuple[int, str]] = []

    def _repl(match: re.Match[str]) -> str:
        start_line = content.count("\n", 0, match.start()) + 1
        sql_body = _compact_ws(match.group(1), max_len=500)
        sql_blocks.append((start_line, sql_body))
        newlines = "\n" * match.group(0).count("\n")
        return f"/* EXEC SQL */{newlines}"

    sanitized = _EXEC_SQL_RE.sub(_repl, content)
    return sanitized, sql_blocks


def extract_c_ast(content: str, path: str, kind: str = "c_source") -> ExtractionResult:
    """Parse C / C header / Pro*C source using Tree-sitter and extract AST-accurate entities & edges."""
    result = ExtractionResult()
    file_label = Path(path).name

    sql_blocks: list[tuple[int, str]] = []
    parse_source = content
    if kind == "proc_c" or "EXEC SQL" in content or "exec sql" in content:
        parse_source, sql_blocks = _preprocess_proc_sql(content)

    source_bytes = parse_source.encode("utf-8", errors="replace")
    parser = tree_sitter.Parser(_C_LANGUAGE)
    tree = parser.parse(source_bytes)
    root = tree.root_node

    function_ranges: list[tuple[int, int, str]] = []

    for node in _walk(root):
        ntype = node.type
        start_line = node.start_point.row + 1
        end_line = node.end_point.row + 1

        # 1. #include directives
        if ntype == "preproc_include":
            path_node = node.child_by_field_name("path")
            if path_node is not None:
                raw_inc = _node_text(source_bytes, path_node).strip()
                is_system = raw_inc.startswith("<") and raw_inc.endswith(">")
                inc_name = raw_inc.strip('<>"')
                if inc_name:
                    inc_kind = "system" if is_system else "local"
                    result.entities.append(
                        EntityRecord(
                            name=inc_name,
                            kind="include",
                            source_path=path,
                            start_line=start_line,
                            end_line=end_line,
                            signature=_compact_ws(_node_text(source_bytes, node)),
                            detail=json.dumps({"include_style": inc_kind}),
                        )
                    )
                    result.edges.append(
                        EdgeRecord(
                            source=file_label,
                            relation="includes",
                            target=inc_name,
                            source_path=path,
                            line=start_line,
                            confidence="ast",
                            detail=inc_kind,
                        )
                    )

        # 2. #define macros
        elif ntype in ("preproc_def", "preproc_function_def"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                macro_name = _node_text(source_bytes, name_node).strip()
                if macro_name:
                    macro_kind = "function_like" if ntype == "preproc_function_def" else "object_like"
                    result.entities.append(
                        EntityRecord(
                            name=macro_name,
                            kind="c_macro",
                            source_path=path,
                            start_line=start_line,
                            end_line=end_line,
                            signature=_compact_ws(_node_text(source_bytes, node)),
                            detail=json.dumps({"macro_kind": macro_kind}),
                        )
                    )

        # 3. Function definitions + function-scoped call graph & type usage
        elif ntype == "function_definition":
            decl = node.child_by_field_name("declarator")
            body = node.child_by_field_name("body")
            fn_name = _extract_identifier_from_declarator(decl, source_bytes)
            if not fn_name:
                continue

            storage = _storage_classes(node, source_bytes)
            if body is not None:
                sig_bytes = source_bytes[node.start_byte:body.start_byte]
                signature = _compact_ws(sig_bytes.decode("utf-8", errors="replace"))
            else:
                signature = _compact_ws(_node_text(source_bytes, node))

            function_ranges.append((start_line, end_line, fn_name))

            result.entities.append(
                EntityRecord(
                    name=fn_name,
                    kind="c_function",
                    source_path=path,
                    start_line=start_line,
                    end_line=end_line,
                    signature=signature,
                    detail=json.dumps({"storage": storage, "is_static": "static" in storage}),
                )
            )

            # Detect Tuxedo service entry point: void SVC_NAME(TPSVCINFO *rqst)
            if "TPSVCINFO" in signature:
                result.entities.append(
                    EntityRecord(
                        name=fn_name,
                        kind="tuxedo_service",
                        source_path=path,
                        start_line=start_line,
                        end_line=end_line,
                        signature=f"TUXEDO ENTRY {signature}",
                    )
                )
                result.edges.append(
                    EdgeRecord(
                        source=fn_name,
                        relation="advertises_tuxedo_service",
                        target=fn_name,
                        source_path=path,
                        line=start_line,
                        confidence="ast",
                        detail="TPSVCINFO",
                    )
                )

            # Extract types referenced in signature + body
            seen_types: set[str] = set()
            for sub in _walk(node):
                if sub.type == "type_identifier":
                    tname = _node_text(source_bytes, sub).strip()
                    if tname and tname not in _BUILTIN_TYPES and tname not in seen_types:
                        seen_types.add(tname)
                        result.edges.append(
                            EdgeRecord(
                                source=fn_name,
                                relation="uses_type",
                                target=tname,
                                source_path=path,
                                line=sub.start_point.row + 1,
                                confidence="ast",
                            )
                        )
                elif sub.type in ("struct_specifier", "union_specifier", "enum_specifier"):
                    tname_node = sub.child_by_field_name("name")
                    if tname_node is not None:
                        tname = _node_text(source_bytes, tname_node).strip()
                        if tname and tname not in seen_types:
                            seen_types.add(tname)
                            result.edges.append(
                                EdgeRecord(
                                    source=fn_name,
                                    relation="uses_type",
                                    target=tname,
                                    source_path=path,
                                    line=sub.start_point.row + 1,
                                    confidence="ast",
                                )
                            )

            # Extract exact function-scoped calls, inline SQL strings, and Pub/Sub references inside body
            if body is not None:
                for sub in _walk(body):
                    if sub.type == "string_literal":
                        str_line = sub.start_point.row + 1
                        raw_str = _node_text(source_bytes, sub).strip('"')
                        # Pub/Sub resource paths inside C string literals
                        for ps_res in _PUBSUB_RESOURCE_RE.findall(raw_str):
                            rel_kind = "publishes_to" if "/topics/" in ps_res.lower() else "consumes_from"
                            result.entities.append(
                                EntityRecord(
                                    name=ps_res,
                                    kind="pubsub_resource",
                                    source_path=path,
                                    start_line=str_line,
                                    end_line=str_line,
                                )
                            )
                            result.edges.append(
                                EdgeRecord(
                                    source=fn_name,
                                    relation=rel_kind,
                                    target=ps_res,
                                    source_path=path,
                                    line=str_line,
                                    confidence="ast",
                                    detail="c_string_literal",
                                )
                            )
                        # Inline Oracle OCI SQL strings inside C functions
                        if _INLINE_SQL_HINT_RE.search(raw_str):
                            for tbl in _SQL_READ_RE.findall(raw_str):
                                if tbl.upper() not in _SQL_STOPWORDS:
                                    result.entities.append(
                                        EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=str_line, end_line=str_line)
                                    )
                                    result.edges.append(
                                        EdgeRecord(
                                            source=fn_name,
                                            relation="reads_table",
                                            target=tbl,
                                            source_path=path,
                                            line=str_line,
                                            confidence="ast",
                                            detail=_compact_ws(raw_str, 160),
                                        )
                                    )
                            for tbl in _SQL_WRITE_RE.findall(raw_str):
                                if tbl.upper() not in _SQL_STOPWORDS:
                                    result.entities.append(
                                        EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=str_line, end_line=str_line)
                                    )
                                    result.edges.append(
                                        EdgeRecord(
                                            source=fn_name,
                                            relation="writes_table",
                                            target=tbl,
                                            source_path=path,
                                            line=str_line,
                                            confidence="ast",
                                            detail=_compact_ws(raw_str, 160),
                                        )
                                    )
                            for routine in _SQL_CALL_RE.findall(raw_str):
                                if routine.upper() not in _SQL_STOPWORDS:
                                    result.entities.append(
                                        EntityRecord(name=routine, kind="oracle_routine", source_path=path, start_line=str_line, end_line=str_line)
                                    )
                                    result.edges.append(
                                        EdgeRecord(
                                            source=fn_name,
                                            relation="calls_sql",
                                            target=routine,
                                            source_path=path,
                                            line=str_line,
                                            confidence="ast",
                                            detail=_compact_ws(raw_str, 160),
                                        )
                                    )
                        continue

                    if sub.type != "call_expression":
                        continue
                    callee_node = sub.child_by_field_name("function")
                    if callee_node is None:
                        continue
                    call_line = sub.start_point.row + 1
                    if callee_node.type == "identifier":
                        callee_name = _node_text(source_bytes, callee_node).strip()
                        if callee_name:
                            result.edges.append(
                                EdgeRecord(
                                    source=fn_name,
                                    relation="calls",
                                    target=callee_name,
                                    source_path=path,
                                    line=call_line,
                                    confidence="ast",
                                    detail="recursive" if callee_name == fn_name else "direct",
                                )
                            )
                            # Tuxedo ATMI calls: tpcall/tpacall/tpforward/tpadvertise/tpenqueue/tpdequeue
                            if callee_name in ("tpcall", "tpacall", "tpforward", "tpadvertise", "tpenqueue", "tpdequeue"):
                                args_node = sub.child_by_field_name("arguments")
                                if args_node is not None:
                                    str_args = [
                                        _node_text(source_bytes, ch).strip('"')
                                        for ch in args_node.named_children
                                        if ch.type == "string_literal"
                                    ]
                                    if str_args:
                                        tux_target = str_args[0]
                                        if callee_name == "tpadvertise":
                                            tux_rel = "advertises_tuxedo_service"
                                        elif callee_name in ("tpenqueue", "tpdequeue"):
                                            tux_rel = "uses_tuxedo_queue"
                                            if len(str_args) >= 2:
                                                tux_target = f"{str_args[0]}/{str_args[1]}"
                                        else:
                                            tux_rel = "calls_tuxedo_service"
                                        result.entities.append(
                                            EntityRecord(name=tux_target, kind="tuxedo_service", source_path=path, start_line=call_line, end_line=call_line)
                                        )
                                        result.edges.append(
                                            EdgeRecord(
                                                source=fn_name,
                                                relation=tux_rel,
                                                target=tux_target,
                                                source_path=path,
                                                line=call_line,
                                                confidence="ast",
                                                detail=callee_name,
                                            )
                                        )
                    elif callee_node.type == "field_expression":
                        field_node = callee_node.child_by_field_name("field")
                        if field_node is not None:
                            callee_name = _node_text(source_bytes, field_node).strip()
                            expr_text = _compact_ws(_node_text(source_bytes, callee_node), max_len=120)
                            if callee_name:
                                result.edges.append(
                                    EdgeRecord(
                                        source=fn_name,
                                        relation="calls_indirect",
                                        target=callee_name,
                                        source_path=path,
                                        line=call_line,
                                        confidence="ast",
                                        detail=expr_text,
                                    )
                                )
                    elif callee_node.type == "parenthesized_expression":
                        callee_text = _compact_ws(_node_text(source_bytes, callee_node), max_len=120)
                        ident = _extract_identifier_from_declarator(callee_node, source_bytes)
                        if ident:
                            result.edges.append(
                                EdgeRecord(
                                    source=fn_name,
                                    relation="calls_indirect",
                                    target=ident,
                                    source_path=path,
                                    line=call_line,
                                    confidence="ast",
                                    detail=callee_text,
                                )
                            )

        # 4. Struct / Union / Enum definitions (and named declarations)
        elif ntype in ("struct_specifier", "union_specifier", "enum_specifier"):
            name_node = node.child_by_field_name("name")
            body_node = node.child_by_field_name("body")
            if name_node is not None and body_node is not None:
                type_name = _node_text(source_bytes, name_node).strip()
                ent_kind = ntype.split("_")[0]  # struct, union, enum
                members: list[str] = []
                if ent_kind in ("struct", "union"):
                    for child in body_node.named_children:
                        if child.type == "field_declaration":
                            fdecl = child.child_by_field_name("declarator")
                            fname = _extract_identifier_from_declarator(fdecl, source_bytes)
                            if fname:
                                members.append(fname)
                else:
                    for child in body_node.named_children:
                        if child.type == "enumerator":
                            ename = child.child_by_field_name("name")
                            if ename is not None:
                                members.append(_node_text(source_bytes, ename).strip())

                result.entities.append(
                    EntityRecord(
                        name=type_name,
                        kind=ent_kind,
                        source_path=path,
                        start_line=start_line,
                        end_line=end_line,
                        signature=f"{ent_kind} {type_name}",
                        detail=json.dumps({"members": members[:30]}),
                    )
                )

        # 5. Typedefs (including `typedef struct { ... } Alias;`)
        elif ntype == "type_definition":
            decl = node.child_by_field_name("declarator")
            alias_name = _extract_identifier_from_declarator(decl, source_bytes)
            if alias_name:
                result.entities.append(
                    EntityRecord(
                        name=alias_name,
                        kind="typedef",
                        source_path=path,
                        start_line=start_line,
                        end_line=end_line,
                        signature=_compact_ws(_node_text(source_bytes, node)),
                    )
                )

        # 6. File-scope declarations: function prototypes & globals
        elif ntype == "declaration" and node.parent is not None and node.parent.type in (
            "translation_unit",
            "preproc_if",
            "preproc_ifdef",
            "preproc_else",
            "preproc_elif",
            "linkage_specification",
        ):
            storage = _storage_classes(node, source_bytes)
            sig = _compact_ws(_node_text(source_bytes, node))
            for child in node.named_children:
                if child.type in (
                    "function_declarator",
                    "pointer_declarator",
                    "init_declarator",
                    "array_declarator",
                    "identifier",
                ):
                    sym_name = _extract_identifier_from_declarator(child, source_bytes)
                    if not sym_name:
                        continue
                    if _has_function_declarator(child):
                        result.entities.append(
                            EntityRecord(
                                name=sym_name,
                                kind="c_prototype",
                                source_path=path,
                                start_line=start_line,
                                end_line=end_line,
                                signature=sig,
                                detail=json.dumps({"storage": storage}),
                            )
                        )
                    else:
                        result.entities.append(
                            EntityRecord(
                                name=sym_name,
                                kind="c_global",
                                source_path=path,
                                start_line=start_line,
                                end_line=end_line,
                                signature=sig,
                                detail=json.dumps({"storage": storage, "is_extern": "extern" in storage}),
                            )
                        )

    # 7. Link embedded Pro*C EXEC SQL blocks to enclosing C functions
    for sql_line, sql_body in sql_blocks:
        enclosing_fn = file_label
        for f_start, f_end, f_name in function_ranges:
            if f_start <= sql_line <= f_end:
                enclosing_fn = f_name
                break

        for tbl in _SQL_READ_RE.findall(sql_body):
            if tbl.upper() in _SQL_STOPWORDS:
                continue
            result.entities.append(
                EntityRecord(
                    name=tbl,
                    kind="sql_reference",
                    source_path=path,
                    start_line=sql_line,
                    end_line=sql_line,
                    signature=sql_body[:160],
                )
            )
            result.edges.append(
                EdgeRecord(
                    source=enclosing_fn,
                    relation="exec_sql",
                    target=tbl,
                    source_path=path,
                    line=sql_line,
                    confidence="ast",
                    detail=sql_body[:160],
                )
            )

        for tbl in _SQL_WRITE_RE.findall(sql_body):
            if tbl.upper() in _SQL_STOPWORDS:
                continue
            result.entities.append(
                EntityRecord(
                    name=tbl,
                    kind="sql_reference",
                    source_path=path,
                    start_line=sql_line,
                    end_line=sql_line,
                    signature=sql_body[:160],
                )
            )
            result.edges.append(
                EdgeRecord(
                    source=enclosing_fn,
                    relation="exec_sql",
                    target=tbl,
                    source_path=path,
                    line=sql_line,
                    confidence="ast",
                    detail=sql_body[:160],
                )
            )

        for routine in _SQL_CALL_RE.findall(sql_body):
            result.entities.append(
                EntityRecord(
                    name=routine,
                    kind="oracle_routine",
                    source_path=path,
                    start_line=sql_line,
                    end_line=sql_line,
                    signature=sql_body[:160],
                )
            )
            result.edges.append(
                EdgeRecord(
                    source=enclosing_fn,
                    relation="calls_sql",
                    target=routine,
                    source_path=path,
                    line=sql_line,
                    confidence="ast",
                    detail=sql_body[:160],
                )
            )

    return result.deduplicate()
