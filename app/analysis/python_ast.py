"""Python stdlib AST analyzer (classes, functions, FastAPI/Flask routes, calls, SQL, Pub/Sub)."""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult

_SQL_READ_RE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_WRITE_RE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_CALL_RE = re.compile(r"\b(?:CALL|EXECUTE)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_INLINE_SQL_HINT_RE = re.compile(
    r"\b(?:SELECT\b.+\bFROM\b|INSERT\s+INTO\b|UPDATE\b.+\bSET\b|DELETE\s+FROM\b|MERGE\s+INTO\b|CALL\s+[A-Za-z])",
    re.I | re.S,
)
_PUBSUB_RE = re.compile(
    r"\b(projects/[^/\s\"']+/topics/[\w.-]+|projects/[^/\s\"']+/subscriptions/[\w.-]+)\b",
    re.I,
)
_SQL_STOPWORDS = {"DUAL", "SELECT", "FROM", "WHERE", "SET", "VALUES", "INTO", "AS", "AND", "OR", "TABLE", "NULL"}
_HTTP_DECORATORS = {"get", "post", "put", "delete", "patch", "route", "api_route"}
_BUILTIN_CALLS = {"print", "len", "str", "int", "float", "bool", "dict", "list", "set", "tuple", "range", "enumerate", "zip", "isinstance", "hasattr", "getattr", "setattr", "min", "max", "sum", "sorted", "any", "all", "super", "open"}


def _attr_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _attr_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _decorator_route(dec: ast.AST) -> tuple[str, str] | None:
    if not isinstance(dec, ast.Call):
        return None
    full = _attr_name(dec.func)
    short = full.rsplit(".", 1)[-1].lower()
    if short not in _HTTP_DECORATORS:
        return None
    route_path = ""
    if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
        route_path = dec.args[0].value
    else:
        for kw in dec.keywords:
            if kw.arg in ("path", "rule") and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                route_path = kw.value.value
                break
    method = "ANY" if short in ("route", "api_route") else short.upper()
    return (method, route_path or "/")


def _scan_strings_in_node(owner: str, node: ast.AST, path: str, result: ExtractionResult) -> None:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            val = sub.value
            line = getattr(sub, "lineno", 1)
            for ps in _PUBSUB_RE.findall(val):
                rel = "publishes_to" if "/topics/" in ps.lower() else "consumes_from"
                result.entities.append(EntityRecord(name=ps, kind="pubsub_resource", source_path=path, start_line=line, end_line=line))
                result.edges.append(EdgeRecord(source=owner, relation=rel, target=ps, source_path=path, line=line, confidence="ast", detail="python_string"))
            if _INLINE_SQL_HINT_RE.search(val):
                snip = re.sub(r"\s+", " ", val).strip()[:160]
                for tbl in _SQL_READ_RE.findall(val):
                    if tbl.upper() not in _SQL_STOPWORDS:
                        result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
                        result.edges.append(EdgeRecord(source=owner, relation="reads_table", target=tbl, source_path=path, line=line, confidence="ast", detail=snip))
                for tbl in _SQL_WRITE_RE.findall(val):
                    if tbl.upper() not in _SQL_STOPWORDS:
                        result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
                        result.edges.append(EdgeRecord(source=owner, relation="writes_table", target=tbl, source_path=path, line=line, confidence="ast", detail=snip))
                for rname in _SQL_CALL_RE.findall(val):
                    if rname.upper() not in _SQL_STOPWORDS:
                        result.entities.append(EntityRecord(name=rname, kind="oracle_routine", source_path=path, start_line=line, end_line=line))
                        result.edges.append(EdgeRecord(source=owner, relation="calls_sql", target=rname, source_path=path, line=line, confidence="ast", detail=snip))


def _extract_fn(fn: ast.FunctionDef | ast.AsyncFunctionDef, class_name: str, path: str, result: ExtractionResult) -> None:
    qname = f"{class_name}.{fn.name}" if class_name else fn.name
    start = fn.lineno
    end = getattr(fn, "end_lineno", start) or start
    args = [a.arg for a in fn.args.args]
    prefix = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
    sig = f"{prefix} {qname}({', '.join(args)})"

    result.entities.append(
        EntityRecord(
            name=qname,
            kind="python_function",
            source_path=path,
            start_line=start,
            end_line=end,
            signature=sig,
            detail=json.dumps({"class": class_name, "is_async": isinstance(fn, ast.AsyncFunctionDef)}),
        )
    )

    for dec in fn.decorator_list:
        route = _decorator_route(dec)
        if route:
            ep = f"{route[0]} {route[1]}"
            result.entities.append(EntityRecord(name=ep, kind="http_endpoint", source_path=path, start_line=start, end_line=start, signature=f"{ep} -> {qname}"))
            result.edges.append(EdgeRecord(source=qname, relation="exposes_endpoint", target=ep, source_path=path, line=start, confidence="ast"))

    for sub in ast.walk(fn):
        if isinstance(sub, ast.Call):
            callee = _attr_name(sub.func)
            if not callee:
                continue
            short = callee.rsplit(".", 1)[-1]
            if short in _BUILTIN_CALLS:
                continue
            target = f"{class_name}.{short}" if callee.startswith("self.") and class_name else short
            result.edges.append(
                EdgeRecord(
                    source=qname,
                    relation="calls",
                    target=target,
                    source_path=path,
                    line=getattr(sub, "lineno", start),
                    confidence="ast",
                    detail=callee[:120],
                )
            )

    _scan_strings_in_node(qname, fn, path, result)


def extract_python_ast(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return result

    file_label = Path(path).name
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                result.entities.append(EntityRecord(name=alias.name, kind="python_import", source_path=path, start_line=node.lineno, end_line=node.lineno))
                result.edges.append(EdgeRecord(source=file_label, relation="imports", target=alias.name, source_path=path, line=node.lineno, confidence="ast"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                full = f"{mod}.{alias.name}" if mod else alias.name
                result.entities.append(EntityRecord(name=full, kind="python_import", source_path=path, start_line=node.lineno, end_line=node.lineno))
                result.edges.append(EdgeRecord(source=file_label, relation="imports", target=full, source_path=path, line=node.lineno, confidence="ast"))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _extract_fn(node, "", path, result)
        elif isinstance(node, ast.ClassDef):
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
            bases = [_attr_name(b) for b in node.bases if _attr_name(b)]
            result.entities.append(
                EntityRecord(
                    name=node.name,
                    kind="python_class",
                    source_path=path,
                    start_line=node.lineno,
                    end_line=end,
                    signature=f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}",
                )
            )
            for base in bases:
                result.edges.append(EdgeRecord(source=node.name, relation="extends", target=base.rsplit(".", 1)[-1], source_path=path, line=node.lineno, confidence="ast"))
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _extract_fn(item, node.name, path, result)

    return result.deduplicate()
