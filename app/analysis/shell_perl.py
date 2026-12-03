"""Shell (.sh/.ksh/.bash) and Perl (.pl/.pm) script analyzers for batch/orchestration code."""
from __future__ import annotations

import re
from pathlib import Path

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult

_SH_FUNC_RE = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*\{?|^\s*function\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_SH_SOURCE_RE = re.compile(r"^\s*(?:source|\.)\s+([^\s;#]+)")
_SH_SQLPLUS_RE = re.compile(r"\b(sqlplus|sqlldr)\b", re.I)
_SH_EXEC_BIN_RE = re.compile(r"(?:^|[;&|]\s*)(/[\w./-]+/(?:bin|scripts|sbin)/([A-Za-z0-9_.-]+))")
_SH_JAVA_JAR_RE = re.compile(r"\bjava\b[^\n]*?-jar\s+([^\s;#]+)")
_SH_SCRIPT_CALL_RE = re.compile(r"\b(?:python3?|perl|ksh|bash|sh)\s+([^\s;#-][^\s;#]*)")

_PERL_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z0-9_:]+)\s*;")
_PERL_USE_RE = re.compile(r"^\s*(?:use|require)\s+([A-Za-z0-9_:]+)")
_PERL_SUB_RE = re.compile(r"^\s*sub\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_PERL_SYS_RE = re.compile(r"\b(?:system|exec)\s*\(\s*['\"]([^'\"]+)['\"]")

_SQL_READ_RE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_WRITE_RE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_CALL_RE = re.compile(r"\b(?:CALL|EXECUTE)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_INLINE_SQL_HINT_RE = re.compile(
    r"\b(?:SELECT\b.+\bFROM\b|INSERT\s+INTO\b|UPDATE\b.+\bSET\b|DELETE\s+FROM\b|MERGE\s+INTO\b|EXEC(?:UTE)?\s+[A-Za-z])",
    re.I | re.S,
)
_PUBSUB_RE = re.compile(
    r"\b(projects/[^/\s\"']+/topics/[\w.-]+|projects/[^/\s\"']+/subscriptions/[\w.-]+)\b",
    re.I,
)
_SQL_STOPWORDS = {"DUAL", "SELECT", "FROM", "WHERE", "SET", "VALUES", "INTO", "AS", "AND", "OR", "TABLE", "NULL", "THE"}


def _extract_sql_and_pubsub(owner: str, text: str, line: int, path: str, result: ExtractionResult) -> None:
    for ps in _PUBSUB_RE.findall(text):
        rel = "publishes_to" if "/topics/" in ps.lower() else "consumes_from"
        result.entities.append(EntityRecord(name=ps, kind="pubsub_resource", source_path=path, start_line=line, end_line=line))
        result.edges.append(EdgeRecord(source=owner, relation=rel, target=ps, source_path=path, line=line, confidence="parsed"))

    if _INLINE_SQL_HINT_RE.search(text):
        for tbl in _SQL_READ_RE.findall(text):
            if tbl.upper() not in _SQL_STOPWORDS:
                result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
                result.edges.append(EdgeRecord(source=owner, relation="reads_table", target=tbl, source_path=path, line=line, confidence="parsed"))
        for tbl in _SQL_WRITE_RE.findall(text):
            if tbl.upper() not in _SQL_STOPWORDS:
                result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
                result.edges.append(EdgeRecord(source=owner, relation="writes_table", target=tbl, source_path=path, line=line, confidence="parsed"))
        for routine in _SQL_CALL_RE.findall(text):
            if routine.upper() not in _SQL_STOPWORDS:
                result.entities.append(EntityRecord(name=routine, kind="oracle_routine", source_path=path, start_line=line, end_line=line))
                result.edges.append(EdgeRecord(source=owner, relation="calls_sql", target=routine, source_path=path, line=line, confidence="parsed"))


def extract_shell(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    script_name = Path(path).name
    result.entities.append(EntityRecord(name=script_name, kind="shell_script", source_path=path, start_line=1, end_line=1, signature=f"shell:{script_name}"))

    for lineno, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        fm = _SH_FUNC_RE.match(line)
        if fm:
            fn = fm.group(1) or fm.group(2)
            if fn:
                result.entities.append(EntityRecord(name=f"{script_name}:{fn}", kind="shell_function", source_path=path, start_line=lineno, end_line=lineno, signature=f"function {fn}"))

        sm = _SH_SOURCE_RE.match(line)
        if sm:
            tgt = Path(sm.group(1).strip("'\"")).name
            if tgt:
                result.edges.append(EdgeRecord(source=script_name, relation="sources_script", target=tgt, source_path=path, line=lineno, confidence="parsed"))

        for bm in _SH_EXEC_BIN_RE.finditer(line):
            bname = bm.group(2)
            result.edges.append(EdgeRecord(source=script_name, relation="runs_command", target=bname, source_path=path, line=lineno, confidence="parsed", detail=bm.group(1)))

        jm = _SH_JAVA_JAR_RE.search(line)
        if jm:
            jar = Path(jm.group(1).strip("'\"")).name
            result.edges.append(EdgeRecord(source=script_name, relation="runs_command", target=jar, source_path=path, line=lineno, confidence="parsed", detail="java -jar"))

        for sc in _SH_SCRIPT_CALL_RE.finditer(line):
            tgt = Path(sc.group(1).strip("'\"")).name
            if tgt and not tgt.startswith("$"):
                result.edges.append(EdgeRecord(source=script_name, relation="runs_command", target=tgt, source_path=path, line=lineno, confidence="parsed"))

        if _SH_SQLPLUS_RE.search(line):
            # Capture @script.sql passed to sqlplus
            for sql_ref in re.findall(r"@([A-Za-z0-9_./-]+\.sql)", line, re.I):
                result.edges.append(EdgeRecord(source=script_name, relation="runs_sql_script", target=Path(sql_ref).name, source_path=path, line=lineno, confidence="parsed"))

    _extract_sql_and_pubsub(script_name, content, 1, path, result)
    return result.deduplicate()


def extract_perl(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    script_name = Path(path).name
    current_pkg = Path(path).stem
    current_owner = script_name
    result.entities.append(EntityRecord(name=script_name, kind="perl_script", source_path=path, start_line=1, end_line=1, signature=f"perl:{script_name}"))

    for lineno, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        pm = _PERL_PKG_RE.match(line)
        if pm:
            current_pkg = pm.group(1)
            result.entities.append(EntityRecord(name=current_pkg, kind="perl_package", source_path=path, start_line=lineno, end_line=lineno))
            continue

        um = _PERL_USE_RE.match(line)
        if um:
            mod = um.group(1)
            if mod not in ("strict", "warnings", "utf8", "constant", "vars", "lib"):
                result.entities.append(EntityRecord(name=mod, kind="perl_import", source_path=path, start_line=lineno, end_line=lineno))
                result.edges.append(EdgeRecord(source=script_name, relation="imports", target=mod, source_path=path, line=lineno, confidence="parsed"))
            continue

        sm = _PERL_SUB_RE.match(line)
        if sm:
            sub_name = f"{current_pkg}::{sm.group(1)}"
            current_owner = sub_name
            result.entities.append(EntityRecord(name=sub_name, kind="perl_sub", source_path=path, start_line=lineno, end_line=lineno, signature=f"sub {sub_name}"))
            continue

        for sys_m in _PERL_SYS_RE.finditer(line):
            cmd_tok = sys_m.group(1).strip().split()[0]
            bname = Path(cmd_tok).name
            if bname:
                result.edges.append(EdgeRecord(source=current_owner, relation="runs_command", target=bname, source_path=path, line=lineno, confidence="parsed", detail=sys_m.group(1)[:140]))

        _extract_sql_and_pubsub(current_owner, line, lineno, path, result)

    return result.deduplicate()
