"""Offline Oracle Exadata DDL, PL/SQL package/routine, and DBMS_XPLAN importer."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult, InventoryItemRecord

_SQL_KEYWORDS = {
    "DUAL", "SELECT", "FROM", "WHERE", "JOIN", "INNER", "LEFT", "RIGHT", "OUTER", "CROSS",
    "ON", "SET", "VALUES", "INTO", "AS", "AND", "OR", "NOT", "IN", "EXISTS", "BEGIN", "END",
    "IF", "THEN", "ELSE", "ELSIF", "LOOP", "FOR", "WHILE", "RETURN", "COMMIT", "ROLLBACK",
    "TABLE", "VIEW", "INDEX", "SEQUENCE", "SYNONYM", "PACKAGE", "BODY", "PROCEDURE", "FUNCTION",
    "TRIGGER", "CURSOR", "OPEN", "FETCH", "CLOSE", "NULL", "TRUE", "FALSE", "SYSDATE",
    "SYSTIMESTAMP", "ROWNUM", "LEVEL", "SQL", "DBMS_OUTPUT", "RAISE_APPLICATION_ERROR",
}

_IDENT = r"[A-Za-z][A-Za-z0-9_$#.]*"

_CREATE_TABLE_RE = re.compile(
    rf"\bCREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+({_IDENT})\s*\((.*?)\)\s*;",
    re.I | re.S,
)
_CREATE_TABLE_SIMPLE_RE = re.compile(
    rf"\bCREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+({_IDENT})\b",
    re.I,
)
_FK_REF_RE = re.compile(rf"\bREFERENCES\s+({_IDENT})", re.I)
_CREATE_VIEW_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:FORCE\s+)?(MATERIALIZED\s+VIEW|VIEW)\s+({_IDENT})\b(.*?)(?:;|$)",
    re.I | re.S,
)
_CREATE_SYNONYM_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:PUBLIC\s+)?SYNONYM\s+({_IDENT})\s+FOR\s+({_IDENT})",
    re.I,
)
_CREATE_INDEX_RE = re.compile(
    rf"\bCREATE\s+(?:UNIQUE\s+|BITMAP\s+)?INDEX\s+({_IDENT})\s+ON\s+({_IDENT})",
    re.I,
)
_CREATE_SEQ_RE = re.compile(rf"\bCREATE\s+SEQUENCE\s+({_IDENT})", re.I)
_CREATE_TRIGGER_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+({_IDENT})\b.*?\bON\s+({_IDENT})",
    re.I | re.S,
)
_CREATE_PKG_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?PACKAGE\s+(BODY\s+)?({_IDENT})\s+(?:AS|IS)\b",
    re.I,
)
_CREATE_STANDALONE_ROUTINE_RE = re.compile(
    rf"\bCREATE\s+(?:OR\s+REPLACE\s+)?(PROCEDURE|FUNCTION)\s+({_IDENT})\b",
    re.I,
)
_NESTED_ROUTINE_RE = re.compile(
    rf"(?im)^\s*(PROCEDURE|FUNCTION)\s+([A-Za-z][A-Za-z0-9_$#]*)\b",
)

_READ_TABLE_RE = re.compile(rf"\b(?:FROM|JOIN)\s+({_IDENT})", re.I)
_WRITE_TABLE_RE = re.compile(rf"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+({_IDENT})", re.I)
_PKG_CALL_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_$#]*\.[A-Za-z][A-Za-z0-9_$#]*)\s*\(", re.I)

# DBMS_XPLAN / EXPLAIN PLAN table row regex
_XPLAN_HEADER_RE = re.compile(r"\|\s*Id\s*\|\s*Operation\s*\|\s*Name\s*\|", re.I)
_XPLAN_ROW_RE = re.compile(
    r"^\|\s*\*?\s*(?P<id>\d+)\s*\|\s*(?P<op>[^|]+?)\s*\|\s*(?P<name>[^|]*?)\s*\|\s*(?P<rows>[^|]*?)\s*\|\s*(?P<bytes>[^|]*?)\s*\|\s*(?P<cost>[^|]*?)\s*\|"
)


def _line_no(content: str, offset: int) -> int:
    return content.count("\n", 0, offset) + 1


def _strip_sql_comments(sql: str) -> str:
    # Replace comments with same number of newlines to preserve line numbers!
    def _preserve_newlines(m: re.Match[str]) -> str:
        return "\n" * m.group(0).count("\n")

    no_block = re.sub(r"/\*.*?\*/", _preserve_newlines, sql, flags=re.S)
    return re.sub(r"--[^\n]*", "", no_block)


def _split_schema_name(ident: str) -> tuple[str, str]:
    clean = ident.strip('"')
    if "." in clean:
        schema, name = clean.split(".", 1)
        return schema, name
    return "", clean


def _valid_object_name(name: str) -> bool:
    upper = name.strip().upper()
    if not upper or upper in _SQL_KEYWORDS:
        return False
    base = upper.split(".", 1)[0]
    if base in _SQL_KEYWORDS:
        return False
    return True


def _extract_sql_block_deps(
    owner: str,
    block: str,
    base_offset: int,
    full_content: str,
    path: str,
    result: ExtractionResult,
) -> tuple[list[str], list[str], list[str]]:
    reads: list[str] = []
    writes: list[str] = []
    calls: list[str] = []

    for m in _READ_TABLE_RE.finditer(block):
        tbl = m.group(1)
        if not _valid_object_name(tbl):
            continue
        reads.append(tbl)
        line = _line_no(full_content, base_offset + m.start())
        result.entities.append(
            EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line)
        )
        result.edges.append(
            EdgeRecord(
                source=owner,
                relation="reads_table",
                target=tbl,
                source_path=path,
                line=line,
                confidence="parsed",
            )
        )

    for m in _WRITE_TABLE_RE.finditer(block):
        tbl = m.group(1)
        if not _valid_object_name(tbl):
            continue
        writes.append(tbl)
        line = _line_no(full_content, base_offset + m.start())
        result.entities.append(
            EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line)
        )
        result.edges.append(
            EdgeRecord(
                source=owner,
                relation="writes_table",
                target=tbl,
                source_path=path,
                line=line,
                confidence="parsed",
            )
        )

    for m in _PKG_CALL_RE.finditer(block):
        callee = m.group(1)
        if not _valid_object_name(callee) or callee.upper() == owner.upper():
            continue
        calls.append(callee)
        line = _line_no(full_content, base_offset + m.start())
        result.edges.append(
            EdgeRecord(
                source=owner,
                relation="calls_routine",
                target=callee,
                source_path=path,
                line=line,
                confidence="parsed",
            )
        )

    return sorted(set(reads)), sorted(set(writes)), sorted(set(calls))


def import_explain_plan(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    if not _XPLAN_HEADER_RE.search(content):
        return result

    plan_name = Path(path).stem
    plan_hash_m = re.search(r"Plan hash value:\s*(\d+)", content, re.I)
    plan_hash = plan_hash_m.group(1) if plan_hash_m else ""

    operations: list[dict[str, Any]] = []
    full_table_scans: list[str] = []
    scanned_objects: list[str] = []
    max_cost = 0

    for lineno, line in enumerate(content.splitlines(), start=1):
        m = _XPLAN_ROW_RE.match(line.strip())
        if not m:
            continue
        op = re.sub(r"\s+", " ", m.group("op")).strip()
        obj_name = m.group("name").strip()
        rows_txt = m.group("rows").strip()
        cost_txt = m.group("cost").strip()
        cost_num_m = re.match(r"(\d+)", cost_txt)
        cost_val = int(cost_num_m.group(1)) if cost_num_m else 0
        max_cost = max(max_cost, cost_val)

        operations.append(
            {
                "id": int(m.group("id")),
                "operation": op,
                "object": obj_name,
                "rows": rows_txt,
                "cost": cost_txt,
            }
        )
        if obj_name:
            scanned_objects.append(obj_name)
            result.edges.append(
                EdgeRecord(
                    source=plan_name,
                    relation="scans_object",
                    target=obj_name,
                    source_path=path,
                    line=lineno,
                    confidence="parsed",
                    detail=f"{op} (cost={cost_txt}, rows={rows_txt})",
                )
            )
            if "TABLE ACCESS FULL" in op.upper():
                full_table_scans.append(obj_name)

    if not operations:
        return result

    attrs = {
        "plan_hash_value": plan_hash,
        "max_cost": max_cost,
        "operation_count": len(operations),
        "scanned_objects": sorted(set(scanned_objects)),
        "full_table_scans": sorted(set(full_table_scans)),
        "operations": operations[:40],
    }

    result.entities.append(
        EntityRecord(
            name=plan_name,
            kind="explain_plan",
            source_path=path,
            start_line=1,
            end_line=1,
            signature=f"EXPLAIN PLAN {plan_name} (cost={max_cost}, FTS={len(set(full_table_scans))})",
        )
    )
    result.inventory_items.append(
        InventoryItemRecord(
            platform="oracle",
            item_type="explain_plan",
            name=plan_name,
            source_path=path,
            start_line=1,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )
    return result.deduplicate()


def import_oracle_sql(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()

    # Check if file also contains a DBMS_XPLAN block
    if _XPLAN_HEADER_RE.search(content):
        result.merge(import_explain_plan(content, path))

    cleaned = _strip_sql_comments(content)
    seen_tables: set[str] = set()

    # 1. Tables + Foreign Key references
    for m in _CREATE_TABLE_RE.finditer(cleaned):
        full_name = m.group(1)
        body = m.group(2)
        schema, name = _split_schema_name(full_name)
        line = _line_no(cleaned, m.start())
        seen_tables.add(full_name.upper())

        fks = sorted({fk for fk in _FK_REF_RE.findall(body) if _valid_object_name(fk)})
        col_lines = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().upper().startswith(("CONSTRAINT", "PRIMARY", "FOREIGN", "UNIQUE", "CHECK"))]

        result.entities.append(
            EntityRecord(name=full_name, kind="oracle_object", source_path=path, start_line=line, end_line=line, signature=f"TABLE {full_name}")
        )
        for fk_tbl in fks:
            result.edges.append(
                EdgeRecord(source=full_name, relation="references_table", target=fk_tbl, source_path=path, line=line, confidence="parsed")
            )
        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type="oracle_table",
                name=name,
                namespace_or_schema=schema,
                source_path=path,
                start_line=line,
                attributes=json.dumps({"full_name": full_name, "approx_columns": len(col_lines), "foreign_keys": fks}, sort_keys=True),
            )
        )

    # Catch CREATE TABLE AS SELECT or tables without trailing semicolon
    for m in _CREATE_TABLE_SIMPLE_RE.finditer(cleaned):
        full_name = m.group(1)
        if full_name.upper() in seen_tables:
            continue
        schema, name = _split_schema_name(full_name)
        line = _line_no(cleaned, m.start())
        result.entities.append(
            EntityRecord(name=full_name, kind="oracle_object", source_path=path, start_line=line, end_line=line, signature=f"TABLE {full_name}")
        )
        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type="oracle_table",
                name=name,
                namespace_or_schema=schema,
                source_path=path,
                start_line=line,
                attributes=json.dumps({"full_name": full_name}, sort_keys=True),
            )
        )

    # 2. Views / Materialized Views
    for m in _CREATE_VIEW_RE.finditer(cleaned):
        vtype = "oracle_materialized_view" if "MATERIALIZED" in m.group(1).upper() else "oracle_view"
        full_name = m.group(2)
        body = m.group(3)
        schema, name = _split_schema_name(full_name)
        line = _line_no(cleaned, m.start())
        result.entities.append(
            EntityRecord(name=full_name, kind="oracle_object", source_path=path, start_line=line, end_line=line, signature=f"{m.group(1).upper()} {full_name}")
        )
        reads, _, _ = _extract_sql_block_deps(full_name, body, m.start(3), cleaned, path, result)
        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type=vtype,
                name=name,
                namespace_or_schema=schema,
                source_path=path,
                start_line=line,
                attributes=json.dumps({"full_name": full_name, "source_tables": reads}, sort_keys=True),
            )
        )

    # 3. Synonyms
    for m in _CREATE_SYNONYM_RE.finditer(cleaned):
        syn = m.group(1)
        target = m.group(2)
        schema, name = _split_schema_name(syn)
        line = _line_no(cleaned, m.start())
        result.entities.append(
            EntityRecord(name=syn, kind="oracle_synonym", source_path=path, start_line=line, end_line=line, signature=f"SYNONYM {syn} FOR {target}")
        )
        result.edges.append(
            EdgeRecord(source=syn, relation="aliases", target=target, source_path=path, line=line, confidence="parsed")
        )
        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type="oracle_synonym",
                name=name,
                namespace_or_schema=schema,
                source_path=path,
                start_line=line,
                attributes=json.dumps({"full_name": syn, "target": target}, sort_keys=True),
            )
        )

    # 4. Indexes, Sequences, Triggers
    for m in _CREATE_INDEX_RE.finditer(cleaned):
        idx_name, tbl = m.group(1), m.group(2)
        schema, name = _split_schema_name(idx_name)
        line = _line_no(cleaned, m.start())
        result.entities.append(EntityRecord(name=idx_name, kind="oracle_index", source_path=path, start_line=line, end_line=line))
        result.edges.append(EdgeRecord(source=idx_name, relation="indexes_table", target=tbl, source_path=path, line=line, confidence="parsed"))
        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type="oracle_index",
                name=name,
                namespace_or_schema=schema,
                source_path=path,
                start_line=line,
                attributes=json.dumps({"full_name": idx_name, "table": tbl}, sort_keys=True),
            )
        )

    for m in _CREATE_SEQ_RE.finditer(cleaned):
        seq_name = m.group(1)
        schema, name = _split_schema_name(seq_name)
        line = _line_no(cleaned, m.start())
        result.entities.append(EntityRecord(name=seq_name, kind="oracle_sequence", source_path=path, start_line=line, end_line=line))
        result.inventory_items.append(
            InventoryItemRecord(platform="oracle", item_type="oracle_sequence", name=name, namespace_or_schema=schema, source_path=path, start_line=line)
        )

    for m in _CREATE_TRIGGER_RE.finditer(cleaned):
        trg_name, tbl = m.group(1), m.group(2)
        schema, name = _split_schema_name(trg_name)
        line = _line_no(cleaned, m.start())
        result.entities.append(EntityRecord(name=trg_name, kind="oracle_trigger", source_path=path, start_line=line, end_line=line))
        result.edges.append(EdgeRecord(source=trg_name, relation="triggers_on", target=tbl, source_path=path, line=line, confidence="parsed"))
        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type="oracle_trigger",
                name=name,
                namespace_or_schema=schema,
                source_path=path,
                start_line=line,
                attributes=json.dumps({"full_name": trg_name, "table": tbl}, sort_keys=True),
            )
        )

    # 5. PL/SQL Packages (spec & body) and nested routines
    pkg_matches = list(_CREATE_PKG_RE.finditer(cleaned))
    for idx, pm in enumerate(pkg_matches):
        is_body = bool(pm.group(1))
        pkg_full = pm.group(2)
        schema, pkg_short = _split_schema_name(pkg_full)
        pkg_line = _line_no(cleaned, pm.start())
        block_start = pm.end()
        block_end = pkg_matches[idx + 1].start() if idx + 1 < len(pkg_matches) else len(cleaned)
        pkg_block = cleaned[block_start:block_end]

        item_type = "oracle_package_body" if is_body else "oracle_package_spec"
        result.entities.append(
            EntityRecord(
                name=pkg_full,
                kind="oracle_package",
                source_path=path,
                start_line=pkg_line,
                end_line=pkg_line,
                signature=f"PACKAGE {'BODY ' if is_body else ''}{pkg_full}",
            )
        )

        nested_matches = list(_NESTED_ROUTINE_RE.finditer(pkg_block))
        routine_names: list[str] = []
        for r_idx, rm in enumerate(nested_matches):
            r_kind = rm.group(1).upper()
            r_name = rm.group(2)
            qualified = f"{pkg_full}.{r_name}"
            routine_names.append(r_name)
            r_line = _line_no(cleaned, block_start + rm.start())
            r_body_start = block_start + rm.end()
            r_body_end = (block_start + nested_matches[r_idx + 1].start()) if r_idx + 1 < len(nested_matches) else block_end
            r_body = cleaned[r_body_start:r_body_end]

            result.entities.append(
                EntityRecord(
                    name=qualified,
                    kind="oracle_routine",
                    source_path=path,
                    start_line=r_line,
                    end_line=r_line,
                    signature=f"{r_kind} {qualified}",
                )
            )
            result.edges.append(
                EdgeRecord(source=pkg_full, relation="contains", target=qualified, source_path=path, line=r_line, confidence="parsed")
            )
            if is_body:
                _extract_sql_block_deps(qualified, r_body, r_body_start, cleaned, path, result)

        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type=item_type,
                name=pkg_short,
                namespace_or_schema=schema,
                source_path=path,
                start_line=pkg_line,
                attributes=json.dumps({"full_name": pkg_full, "routines": sorted(set(routine_names))}, sort_keys=True),
            )
        )

    # 6. Standalone Procedures / Functions
    standalone_matches = list(_CREATE_STANDALONE_ROUTINE_RE.finditer(cleaned))
    for idx, sm in enumerate(standalone_matches):
        r_kind = sm.group(1).upper()
        full_name = sm.group(2)
        schema, short_name = _split_schema_name(full_name)
        line = _line_no(cleaned, sm.start())
        r_end = standalone_matches[idx + 1].start() if idx + 1 < len(standalone_matches) else len(cleaned)
        r_body = cleaned[sm.end():r_end]

        result.entities.append(
            EntityRecord(name=full_name, kind="oracle_routine", source_path=path, start_line=line, end_line=line, signature=f"{r_kind} {full_name}")
        )
        reads, writes, calls = _extract_sql_block_deps(full_name, r_body, sm.end(), cleaned, path, result)
        result.inventory_items.append(
            InventoryItemRecord(
                platform="oracle",
                item_type=f"oracle_{r_kind.lower()}",
                name=short_name,
                namespace_or_schema=schema,
                source_path=path,
                start_line=line,
                attributes=json.dumps({"full_name": full_name, "reads": reads, "writes": writes, "calls": calls}, sort_keys=True),
            )
        )

    # 7. Loose SQL statements outside views/packages/routines (e.g., ad-hoc SQL scripts)
    if not pkg_matches and not standalone_matches:
        file_owner = Path(path).name
        for m in _READ_TABLE_RE.finditer(cleaned):
            tbl = m.group(1)
            if _valid_object_name(tbl):
                line = _line_no(cleaned, m.start())
                result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
                result.edges.append(EdgeRecord(source=file_owner, relation="reads_table", target=tbl, source_path=path, line=line, confidence="parsed"))
        for m in _WRITE_TABLE_RE.finditer(cleaned):
            tbl = m.group(1)
            if _valid_object_name(tbl):
                line = _line_no(cleaned, m.start())
                result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
                result.edges.append(EdgeRecord(source=file_owner, relation="writes_table", target=tbl, source_path=path, line=line, confidence="parsed"))

    return result.deduplicate()
