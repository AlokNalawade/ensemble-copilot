"""Tree-sitter based Java AST analyzer (classes, Spring endpoints, JPA/JDBC SQL, Pub/Sub, JNI)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import tree_sitter
import tree_sitter_java

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult

_JAVA_LANGUAGE = tree_sitter.Language(tree_sitter_java.language())

_HTTP_MAPPING_ANNOTATIONS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
    "RequestMapping": "ANY",
    "GET": "GET",
    "POST": "POST",
    "PUT": "PUT",
    "DELETE": "DELETE",
    "PATCH": "PATCH",
}

_SQL_READ_RE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_WRITE_RE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_CALL_RE = re.compile(r"\b(?:CALL|EXECUTE)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_INLINE_SQL_HINT_RE = re.compile(
    r"\b(?:SELECT\b.+\bFROM\b|INSERT\s+INTO\b|UPDATE\b.+\bSET\b|DELETE\s+FROM\b|MERGE\s+INTO\b|CALL\s+[A-Za-z])",
    re.I | re.S,
)
_PUBSUB_RESOURCE_RE = re.compile(
    r"\b(projects/[^/\s\"']+/topics/[\w.-]+|projects/[^/\s\"']+/subscriptions/[\w.-]+)\b",
    re.I,
)
_SQL_STOPWORDS = {
    "DUAL", "SELECT", "FROM", "WHERE", "SET", "VALUES", "INTO", "AS", "AND", "OR",
    "THE", "THIS", "THAT", "TABLE", "INDEX", "VIEW", "NULL", "TRUE", "FALSE",
}
_STDLIB_RECEIVERS = {"System", "Math", "Objects", "Collections", "Arrays", "Optional", "String", "Integer", "Long", "Double", "log", "logger", "LOGGER"}
_QUOTED_STR_RE = re.compile(r'"([^"]*)"')
_NAME_ATTR_RE = re.compile(r'\b(?:name|value|path)\s*=\s*"([^"]+)"')


def _text(src: bytes, node: tree_sitter.Node | None) -> str:
    if node is None:
        return ""
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _compact(text: str, max_len: int = 240) -> str:
    c = re.sub(r"\s+", " ", text).strip()
    return c if len(c) <= max_len else c[: max_len - 1] + "…"


def _walk(node: tree_sitter.Node):
    yield node
    for child in node.children:
        yield from _walk(child)


def _extract_annotations_and_modifiers(node: tree_sitter.Node, src: bytes) -> tuple[list[tuple[str, str]], set[str]]:
    """Return ([(annotation_name, raw_text)], {modifier_keywords})."""
    annotations: list[tuple[str, str]] = []
    modifiers: set[str] = set()
    for child in node.children:
        if child.type == "modifiers":
            for mchild in child.children:
                if mchild.type in ("marker_annotation", "annotation"):
                    aname = _text(src, mchild.child_by_field_name("name")).rsplit(".", 1)[-1]
                    annotations.append((aname, _compact(_text(src, mchild), 300)))
                elif not mchild.is_named:
                    modifiers.add(_text(src, mchild).strip())
    return annotations, modifiers


def _first_string_arg(raw_ann: str) -> str:
    m = _NAME_ATTR_RE.search(raw_ann)
    if m:
        return m.group(1)
    q = _QUOTED_STR_RE.search(raw_ann)
    return q.group(1) if q else ""


def _simple_type_name(type_text: str) -> str:
    # Strip generics, array brackets, package prefixes: java.util.List<Invoice> -> List
    base = type_text.split("<", 1)[0].replace("[]", "").strip()
    return base.rsplit(".", 1)[-1] if "." in base else base


def _join_paths(base: str, sub: str) -> str:
    b = base.strip()
    s = sub.strip()
    if not b:
        return s or "/"
    if not s:
        return b
    return b.rstrip("/") + "/" + s.lstrip("/")


def _extract_sql_from_text(
    owner: str,
    raw_text: str,
    line: int,
    path: str,
    result: ExtractionResult,
) -> None:
    if not _INLINE_SQL_HINT_RE.search(raw_text):
        return
    snippet = _compact(raw_text, 160)
    for tbl in _SQL_READ_RE.findall(raw_text):
        if tbl.upper() not in _SQL_STOPWORDS:
            result.entities.append(
                EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line)
            )
            result.edges.append(
                EdgeRecord(source=owner, relation="reads_table", target=tbl, source_path=path, line=line, confidence="ast", detail=snippet)
            )
    for tbl in _SQL_WRITE_RE.findall(raw_text):
        if tbl.upper() not in _SQL_STOPWORDS:
            result.entities.append(
                EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line)
            )
            result.edges.append(
                EdgeRecord(source=owner, relation="writes_table", target=tbl, source_path=path, line=line, confidence="ast", detail=snippet)
            )
    for routine in _SQL_CALL_RE.findall(raw_text):
        if routine.upper() not in _SQL_STOPWORDS:
            result.entities.append(
                EntityRecord(name=routine, kind="oracle_routine", source_path=path, start_line=line, end_line=line)
            )
            result.edges.append(
                EdgeRecord(source=owner, relation="calls_sql", target=routine, source_path=path, line=line, confidence="ast", detail=snippet)
            )


def _extract_pubsub_from_text(
    owner: str,
    raw_text: str,
    line: int,
    path: str,
    result: ExtractionResult,
) -> None:
    for ps_res in _PUBSUB_RESOURCE_RE.findall(raw_text):
        rel_kind = "publishes_to" if "/topics/" in ps_res.lower() else "consumes_from"
        result.entities.append(
            EntityRecord(name=ps_res, kind="pubsub_resource", source_path=path, start_line=line, end_line=line)
        )
        result.edges.append(
            EdgeRecord(source=owner, relation=rel_kind, target=ps_res, source_path=path, line=line, confidence="ast", detail="java_string")
        )


def _collect_field_types(body_node: tree_sitter.Node | None, src: bytes) -> dict[str, str]:
    fields: dict[str, str] = {}
    if body_node is None:
        return fields
    for child in body_node.named_children:
        if child.type == "field_declaration":
            type_node = child.child_by_field_name("type")
            ftype = _simple_type_name(_text(src, type_node))
            if not ftype:
                continue
            for sub in child.named_children:
                if sub.type == "variable_declarator":
                    vname = _text(src, sub.child_by_field_name("name")).strip()
                    if vname:
                        fields[vname] = ftype
    return fields


def _collect_param_types(params_node: tree_sitter.Node | None, src: bytes) -> dict[str, str]:
    params: dict[str, str] = {}
    if params_node is None:
        return params
    for child in params_node.named_children:
        if child.type in ("formal_parameter", "spread_parameter"):
            tname = _simple_type_name(_text(src, child.child_by_field_name("type")))
            vname = _text(src, child.child_by_field_name("name")).strip()
            if tname and vname:
                params[vname] = tname
    return params


def _extract_type_decl(
    node: tree_sitter.Node,
    src: bytes,
    path: str,
    package_name: str,
    result: ExtractionResult,
) -> None:
    kind_map = {
        "class_declaration": "java_class",
        "interface_declaration": "java_interface",
        "enum_declaration": "java_enum",
        "record_declaration": "java_record",
    }
    ent_kind = kind_map.get(node.type)
    if not ent_kind:
        return

    name_node = node.child_by_field_name("name")
    type_name = _text(src, name_node).strip()
    if not type_name:
        return

    start_line = node.start_point.row + 1
    end_line = node.end_point.row + 1
    annotations, modifiers = _extract_annotations_and_modifiers(node, src)
    ann_names = [a[0] for a in annotations]

    fqn = f"{package_name}.{type_name}" if package_name else type_name
    result.entities.append(
        EntityRecord(
            name=type_name,
            kind=ent_kind,
            source_path=path,
            start_line=start_line,
            end_line=end_line,
            signature=f"{ent_kind.replace('java_', '')} {fqn}",
            detail=json.dumps({"package": package_name, "fqn": fqn, "annotations": ann_names, "modifiers": sorted(modifiers)}),
        )
    )

    # Superclass & interfaces
    super_node = node.child_by_field_name("superclass")
    if super_node is not None:
        for sub in _walk(super_node):
            if sub.type == "type_identifier":
                sname = _text(src, sub).strip()
                if sname:
                    result.edges.append(
                        EdgeRecord(source=type_name, relation="extends", target=sname, source_path=path, line=sub.start_point.row + 1, confidence="ast")
                    )
                    break

    iface_node = node.child_by_field_name("interfaces")
    if iface_node is not None:
        for sub in iface_node.named_children:
            if sub.type == "type_list":
                for tchild in sub.named_children:
                    iname = _simple_type_name(_text(src, tchild))
                    if iname:
                        result.edges.append(
                            EdgeRecord(source=type_name, relation="implements", target=iname, source_path=path, line=tchild.start_point.row + 1, confidence="ast")
                        )

    # Class-level annotations: @Table(name=...), @RequestMapping / @Path base path
    base_http_path = ""
    for aname, araw in annotations:
        if aname == "Table":
            tbl = _first_string_arg(araw)
            if tbl:
                result.edges.append(
                    EdgeRecord(source=type_name, relation="maps_table", target=tbl, source_path=path, line=start_line, confidence="ast", detail=araw)
                )
        elif aname in ("RequestMapping", "Path"):
            base_http_path = _first_string_arg(araw) or base_http_path
        _extract_pubsub_from_text(type_name, araw, start_line, path, result)

    body_node = node.child_by_field_name("body")
    if body_node is None:
        return

    field_types = _collect_field_types(body_node, src)

    for member in body_node.named_children:
        if member.type in kind_map:
            _extract_type_decl(member, src, path, package_name, result)
            continue

        if member.type not in ("method_declaration", "constructor_declaration"):
            continue

        m_name = _text(src, member.child_by_field_name("name")).strip()
        if not m_name:
            continue

        qualified_method = f"{type_name}.{m_name}"
        m_start = member.start_point.row + 1
        m_end = member.end_point.row + 1
        m_anns, m_mods = _extract_annotations_and_modifiers(member, src)
        m_body = member.child_by_field_name("body")

        if m_body is not None:
            sig = _compact(src[member.start_byte:m_body.start_byte].decode("utf-8", errors="replace"))
        else:
            sig = _compact(_text(src, member))

        is_native = "native" in m_mods
        result.entities.append(
            EntityRecord(
                name=qualified_method,
                kind="java_method",
                source_path=path,
                start_line=m_start,
                end_line=m_end,
                signature=sig,
                detail=json.dumps(
                    {
                        "class": type_name,
                        "method": m_name,
                        "package": package_name,
                        "annotations": [a[0] for a in m_anns],
                        "modifiers": sorted(m_mods),
                        "is_native": is_native,
                    }
                ),
            )
        )

        # JNI native method bridge to C!
        if is_native:
            result.edges.append(
                EdgeRecord(
                    source=qualified_method,
                    relation="jni_calls",
                    target=m_name,
                    source_path=path,
                    line=m_start,
                    confidence="ast",
                    detail="jni_native_method",
                )
            )

        # Method-level annotations: REST endpoints, JPA @Query, Pub/Sub listeners
        http_method = ""
        method_path = ""
        has_http_ann = False
        for aname, araw in m_anns:
            if aname in _HTTP_MAPPING_ANNOTATIONS:
                has_http_ann = True
                http_method = _HTTP_MAPPING_ANNOTATIONS[aname]
                p_arg = _first_string_arg(araw)
                if p_arg:
                    method_path = p_arg
            elif aname == "Path":
                has_http_ann = True
                method_path = _first_string_arg(araw) or method_path
            elif aname in ("Query", "NamedQuery", "Select", "Update", "Insert", "Delete"):
                q_str = _first_string_arg(araw)
                if q_str:
                    _extract_sql_from_text(qualified_method, q_str, m_start, path, result)
            _extract_pubsub_from_text(qualified_method, araw, m_start, path, result)

        if has_http_ann:
            full_route = _join_paths(base_http_path, method_path)
            endpoint_label = f"{http_method or 'ANY'} {full_route}"
            result.entities.append(
                EntityRecord(
                    name=endpoint_label,
                    kind="http_endpoint",
                    source_path=path,
                    start_line=m_start,
                    end_line=m_start,
                    signature=f"{endpoint_label} -> {qualified_method}",
                )
            )
            result.edges.append(
                EdgeRecord(
                    source=qualified_method,
                    relation="exposes_endpoint",
                    target=endpoint_label,
                    source_path=path,
                    line=m_start,
                    confidence="ast",
                )
            )

        if m_body is None:
            continue

        # Collect parameter & local variable types for receiver type resolution
        var_types = dict(field_types)
        var_types.update(_collect_param_types(member.child_by_field_name("parameters"), src))
        for sub in _walk(m_body):
            if sub.type == "local_variable_declaration":
                t_txt = _simple_type_name(_text(src, sub.child_by_field_name("type")))
                if t_txt and t_txt != "var":
                    for decl in sub.named_children:
                        if decl.type == "variable_declarator":
                            vn = _text(src, decl.child_by_field_name("name")).strip()
                            if vn:
                                var_types[vn] = t_txt

        # Walk method body for calls, instantiations, inline SQL, and Pub/Sub paths
        for sub in _walk(m_body):
            s_line = sub.start_point.row + 1
            if sub.type == "method_invocation":
                callee_name = _text(src, sub.child_by_field_name("name")).strip()
                obj_node = sub.child_by_field_name("object")
                obj_txt = _text(src, obj_node).strip() if obj_node is not None else ""
                if not callee_name:
                    continue
                if obj_txt in _STDLIB_RECEIVERS or obj_txt.startswith("System."):
                    continue

                if not obj_txt or obj_txt == "this":
                    target_sym = f"{type_name}.{callee_name}"
                    detail = "same_class"
                elif obj_txt in var_types:
                    target_sym = f"{var_types[obj_txt]}.{callee_name}"
                    detail = f"{obj_txt}.{callee_name}"
                elif obj_txt and obj_txt[0].isupper() and "." not in obj_txt:
                    target_sym = f"{obj_txt}.{callee_name}"
                    detail = "static_call"
                else:
                    target_sym = callee_name
                    detail = f"{obj_txt}.{callee_name}" if obj_txt else "direct"

                result.edges.append(
                    EdgeRecord(
                        source=qualified_method,
                        relation="calls",
                        target=target_sym,
                        source_path=path,
                        line=s_line,
                        confidence="ast",
                        detail=detail[:120],
                    )
                )

                # WebLogic WTC / Tuxedo Jolt calls: tpcall("SVC", ...) / tpacall("SVC", ...)
                if callee_name in ("tpcall", "tpacall", "tpenqueue", "tpdequeue"):
                    args_node = sub.child_by_field_name("arguments")
                    if args_node is not None:
                        for ach in args_node.named_children:
                            if ach.type == "string_literal":
                                svc_name = _text(src, ach).strip('"')
                                if svc_name:
                                    result.entities.append(EntityRecord(name=svc_name, kind="tuxedo_service", source_path=path, start_line=s_line, end_line=s_line))
                                    result.edges.append(
                                        EdgeRecord(
                                            source=qualified_method,
                                            relation="calls_tuxedo_service",
                                            target=svc_name,
                                            source_path=path,
                                            line=s_line,
                                            confidence="ast",
                                            detail=f"wtc_jolt:{callee_name}",
                                        )
                                    )
                                break

            elif sub.type == "object_creation_expression":
                created_type = _simple_type_name(_text(src, sub.child_by_field_name("type")))
                if created_type == "JoltRemoteService":
                    args_node = sub.child_by_field_name("arguments")
                    if args_node is not None:
                        for ach in args_node.named_children:
                            if ach.type == "string_literal":
                                svc_name = _text(src, ach).strip('"')
                                if svc_name:
                                    result.entities.append(EntityRecord(name=svc_name, kind="tuxedo_service", source_path=path, start_line=s_line, end_line=s_line))
                                    result.edges.append(
                                        EdgeRecord(source=qualified_method, relation="calls_tuxedo_service", target=svc_name, source_path=path, line=s_line, confidence="ast", detail="JoltRemoteService")
                                    )
                                break
                if created_type and created_type not in {"StringBuilder", "StringBuffer", "ArrayList", "HashMap", "HashSet", "RuntimeException", "IllegalArgumentException", "Exception"}:
                    result.edges.append(
                        EdgeRecord(
                            source=qualified_method,
                            relation="instantiates",
                            target=created_type,
                            source_path=path,
                            line=s_line,
                            confidence="ast",
                        )
                    )

            elif sub.type == "string_literal":
                raw_s = _text(src, sub).strip('"')
                _extract_sql_from_text(qualified_method, raw_s, s_line, path, result)
                _extract_pubsub_from_text(qualified_method, raw_s, s_line, path, result)


def extract_java_ast(content: str, path: str) -> ExtractionResult:
    """Parse Java source using Tree-sitter and extract AST-accurate entities & edges."""
    result = ExtractionResult()
    source_bytes = content.encode("utf-8", errors="replace")
    parser = tree_sitter.Parser(_JAVA_LANGUAGE)
    tree = parser.parse(source_bytes)
    root = tree.root_node

    package_name = ""
    file_label = Path(path).name

    for child in root.named_children:
        if child.type == "package_declaration":
            # Extract package dotted identifier
            pkg_txt = _text(source_bytes, child)
            pkg_m = re.search(r"package\s+([A-Za-z0-9_.]+)\s*;", pkg_txt)
            if pkg_m:
                package_name = pkg_m.group(1)
                result.entities.append(
                    EntityRecord(
                        name=package_name,
                        kind="java_package",
                        source_path=path,
                        start_line=child.start_point.row + 1,
                        end_line=child.end_point.row + 1,
                    )
                )
        elif child.type == "import_declaration":
            imp_txt = _text(source_bytes, child)
            imp_m = re.search(r"import\s+(?:static\s+)?([A-Za-z0-9_.*]+)\s*;", imp_txt)
            if imp_m:
                imp_name = imp_m.group(1)
                line = child.start_point.row + 1
                result.entities.append(
                    EntityRecord(name=imp_name, kind="java_import", source_path=path, start_line=line, end_line=line)
                )
                result.edges.append(
                    EdgeRecord(source=file_label, relation="imports", target=imp_name, source_path=path, line=line, confidence="ast")
                )
        elif child.type in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration"):
            _extract_type_decl(child, source_bytes, path, package_name, result)

    return result.deduplicate()
