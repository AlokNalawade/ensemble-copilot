"""Offline Oracle Tuxedo (ubbconfig, dmconfig, FML/FML32) and COBOL/Copybook analyzers."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult, InventoryItemRecord

# --- Tuxedo ---
_TUX_SECTION_RE = re.compile(r"^\s*\*([A-Z0-9_]+)\b")
_TUX_KV_RE = re.compile(r'([A-Za-z0-9_]+)\s*=\s*(?:"([^"]*)"|([^\s]+))')
_FML_LINE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+(\d+)\s+(short|long|char|float|double|string|carray|ptr|fml32|view32|mbstring)\b",
    re.I,
)

# --- COBOL ---
_COBOL_PROG_ID_RE = re.compile(r"\bPROGRAM-ID\.\s*([A-Za-z0-9_-]+)", re.I)
_COBOL_COPY_RE = re.compile(r"\bCOPY\s+['\"]?([A-Za-z0-9_.-]+)['\"]?", re.I)
_COBOL_CALL_RE = re.compile(r"\bCALL\s+['\"]([A-Za-z0-9_-]+)['\"]", re.I)
_COBOL_RECORD_RE = re.compile(r"^\s{0,12}(01|05|10|77)\s+([A-Za-z][A-Za-z0-9_-]*)\b(.*)", re.I)
_COBOL_EXEC_SQL_RE = re.compile(r"\bEXEC\s+SQL\b(.*?)\bEND-EXEC\b", re.I | re.S)
_SQL_READ_RE = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_WRITE_RE = re.compile(r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)
_SQL_CALL_RE = re.compile(r"\b(?:CALL|EXECUTE)\s+([A-Za-z][A-Za-z0-9_$#.]*)", re.I)


def import_tuxedo_config(content: str, path: str) -> ExtractionResult:
    """Parse Oracle Tuxedo UBBCONFIG (*MACHINES, *GROUPS, *SERVERS, *SERVICES) and DMCONFIG."""
    result = ExtractionResult()
    fname = Path(path).name

    section = ""
    current_entry_lines: list[tuple[int, str]] = []

    def _flush_entry() -> None:
        if not current_entry_lines or not section:
            return
        start_line = current_entry_lines[0][0]
        joined = " ".join(ln for _, ln in current_entry_lines).strip()
        if not joined:
            return
        first_tok = joined.split()[0].strip('"')
        if first_tok.startswith("DEFAULT:"):
            return
        kvs = {m.group(1).upper(): (m.group(2) if m.group(2) is not None else m.group(3)) for m in _TUX_KV_RE.finditer(joined)}

        if section == "SERVERS":
            srv_bin = Path(first_tok).name
            srvgrp = kvs.get("SRVGRP", "")
            srvid = kvs.get("SRVID", "")
            clopt = kvs.get("CLOPT", "")
            item_name = f"{srv_bin}:{srvid}" if srvid else srv_bin
            attrs = {"binary": srv_bin, "srvgrp": srvgrp, "srvid": srvid, "clopt": clopt, "rqaddr": kvs.get("RQADDR", "")}
            result.entities.append(EntityRecord(name=srv_bin, kind="tuxedo_server", source_path=path, start_line=start_line, end_line=start_line, signature=f"TUXEDO SERVER {srv_bin} (SRVGRP={srvgrp})"))
            result.edges.append(EdgeRecord(source=srv_bin, relation="runs_command", target=srv_bin, source_path=path, line=start_line, confidence="parsed", detail=clopt[:140]))
            if srvgrp:
                result.edges.append(EdgeRecord(source=srv_bin, relation="belongs_to_group", target=srvgrp, source_path=path, line=start_line, confidence="parsed"))
            result.inventory_items.append(InventoryItemRecord(platform="tuxedo", item_type="tuxedo_server", name=item_name, namespace_or_schema=srvgrp, source_path=path, start_line=start_line, attributes=json.dumps(attrs, sort_keys=True)))

        elif section == "SERVICES":
            svc_name = first_tok
            attrs = {"load": kvs.get("LOAD", ""), "prio": kvs.get("PRIO", ""), "svctimeout": kvs.get("SVCTIMEOUT", ""), "autotran": kvs.get("AUTOTRAN", "")}
            result.entities.append(EntityRecord(name=svc_name, kind="tuxedo_service", source_path=path, start_line=start_line, end_line=start_line, signature=f"TUXEDO SERVICE {svc_name}"))
            result.inventory_items.append(InventoryItemRecord(platform="tuxedo", item_type="tuxedo_service", name=svc_name, source_path=path, start_line=start_line, attributes=json.dumps(attrs, sort_keys=True)))

        elif section == "GROUPS":
            grp_name = first_tok
            attrs = {"lmid": kvs.get("LMID", ""), "grpno": kvs.get("GRPNO", ""), "tmsname": kvs.get("TMSNAME", ""), "openinfo_present": "OPENINFO" in kvs}
            result.entities.append(EntityRecord(name=grp_name, kind="tuxedo_group", source_path=path, start_line=start_line, end_line=start_line))
            result.inventory_items.append(InventoryItemRecord(platform="tuxedo", item_type="tuxedo_group", name=grp_name, source_path=path, start_line=start_line, attributes=json.dumps(attrs, sort_keys=True)))

        elif section in ("DM_LOCAL_SERVICES", "DM_REMOTE_SERVICES"):
            svc_name = first_tok
            rname = kvs.get("RNAME", svc_name)
            rdom = kvs.get("RDOM", "")
            ldom = kvs.get("LDOM", "")
            item_type = "tuxedo_dm_local_service" if section == "DM_LOCAL_SERVICES" else "tuxedo_dm_remote_service"
            attrs = {"rname": rname, "rdom": rdom, "ldom": ldom, "config_file": fname}
            result.entities.append(EntityRecord(name=svc_name, kind="tuxedo_service", source_path=path, start_line=start_line, end_line=start_line, signature=f"{section} {svc_name}"))
            if rdom:
                result.edges.append(EdgeRecord(source=svc_name, relation="bridges_tuxedo_domain", target=rdom, source_path=path, line=start_line, confidence="parsed", detail=f"rname={rname}"))
            result.inventory_items.append(InventoryItemRecord(platform="tuxedo", item_type=item_type, name=svc_name, namespace_or_schema=ldom or rdom, source_path=path, start_line=start_line, attributes=json.dumps(attrs, sort_keys=True)))

    for lineno, raw in enumerate(content.splitlines(), start=1):
        # Strip Tuxedo '#' comments (outside quotes)
        line = re.sub(r"#.*$", "", raw).rstrip()
        if not line.strip():
            continue
        sec_m = _TUX_SECTION_RE.match(line)
        if sec_m:
            _flush_entry()
            current_entry_lines = []
            section = sec_m.group(1).upper()
            continue
        if not section:
            continue
        # Continuation lines in UBBCONFIG/DMCONFIG are indented
        if raw[0].isspace() and current_entry_lines:
            current_entry_lines.append((lineno, line.strip()))
        else:
            _flush_entry()
            current_entry_lines = [(lineno, line.strip())]

    _flush_entry()
    return result.deduplicate()


def import_fml_table(content: str, path: str) -> ExtractionResult:
    """Parse Tuxedo FML / FML32 field table definitions."""
    result = ExtractionResult()
    base_num = 0
    table_name = Path(path).stem
    fields: list[dict[str, Any]] = []

    for lineno, raw in enumerate(content.splitlines(), start=1):
        line = re.sub(r"#.*$", "", raw).strip()
        if not line or line.startswith("$"):
            continue
        base_m = re.match(r"^\*base\s+(\d+)", line, re.I)
        if base_m:
            base_num = int(base_m.group(1))
            continue
        fm = _FML_LINE_RE.match(line)
        if fm:
            fname = fm.group(1)
            fnum = base_num + int(fm.group(2))
            ftype = fm.group(3).lower()
            fields.append({"name": fname, "number": fnum, "type": ftype})
            result.entities.append(
                EntityRecord(
                    name=fname,
                    kind="fml_field",
                    source_path=path,
                    start_line=lineno,
                    end_line=lineno,
                    signature=f"FML {fname} ({ftype}, id={fnum})",
                )
            )

    if fields:
        result.inventory_items.append(
            InventoryItemRecord(
                platform="tuxedo",
                item_type="fml_field_table",
                name=table_name,
                source_path=path,
                start_line=1,
                attributes=json.dumps({"field_count": len(fields), "fields": fields[:60]}, sort_keys=True),
            )
        )
    return result.deduplicate()


def extract_cobol(content: str, path: str) -> ExtractionResult:
    """Parse COBOL programs (.cbl/.cob) and copybook data structures (.cpy)."""
    result = ExtractionResult()
    fname = Path(path).stem
    prog_m = _COBOL_PROG_ID_RE.search(content)
    owner = prog_m.group(1).strip() if prog_m else fname

    if prog_m:
        line = content.count("\n", 0, prog_m.start()) + 1
        result.entities.append(EntityRecord(name=owner, kind="cobol_program", source_path=path, start_line=line, end_line=line, signature=f"PROGRAM-ID. {owner}"))
    elif Path(path).suffix.lower() == ".cpy":
        result.entities.append(EntityRecord(name=owner, kind="cobol_copybook", source_path=path, start_line=1, end_line=1, signature=f"COPYBOOK {owner}"))

    records: list[str] = []
    for lineno, raw in enumerate(content.splitlines(), start=1):
        # Ignore classic fixed-format comment column 7 ('*' or '/')
        if len(raw) >= 7 and raw[6] in ("*", "/"):
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("*>"):
            continue

        # Remove sequence area columns 1-6 when numeric
        body = raw[6:] if len(raw) > 6 and raw[:6].strip().isdigit() else raw

        for cm in _COBOL_COPY_RE.finditer(body):
            cpy = cm.group(1).rstrip(".")
            result.entities.append(EntityRecord(name=cpy, kind="cobol_copybook", source_path=path, start_line=lineno, end_line=lineno))
            result.edges.append(EdgeRecord(source=owner, relation="copies_copybook", target=cpy, source_path=path, line=lineno, confidence="parsed"))

        for call_m in _COBOL_CALL_RE.finditer(body):
            subprog = call_m.group(1)
            result.edges.append(EdgeRecord(source=owner, relation="calls", target=subprog, source_path=path, line=lineno, confidence="parsed"))

        rec_m = _COBOL_RECORD_RE.match(body)
        if rec_m:
            level = rec_m.group(1)
            rec_name = rec_m.group(2).rstrip(".")
            rest = rec_m.group(3).strip()
            if rec_name.upper() != "FILLER":
                ekind = "cobol_record" if level in ("01", "77") else "cobol_field"
                if level == "01":
                    records.append(rec_name)
                result.entities.append(
                    EntityRecord(
                        name=rec_name,
                        kind=ekind,
                        source_path=path,
                        start_line=lineno,
                        end_line=lineno,
                        signature=f"{level} {rec_name} {rest[:80]}".strip(),
                    )
                )

    for sql_m in _COBOL_EXEC_SQL_RE.finditer(content):
        line = content.count("\n", 0, sql_m.start()) + 1
        sql_body = re.sub(r"\s+", " ", sql_m.group(1)).strip()
        for tbl in _SQL_READ_RE.findall(sql_body):
            result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
            result.edges.append(EdgeRecord(source=owner, relation="exec_sql", target=tbl, source_path=path, line=line, confidence="parsed", detail=sql_body[:160]))
        for tbl in _SQL_WRITE_RE.findall(sql_body):
            result.entities.append(EntityRecord(name=tbl, kind="sql_reference", source_path=path, start_line=line, end_line=line))
            result.edges.append(EdgeRecord(source=owner, relation="exec_sql", target=tbl, source_path=path, line=line, confidence="parsed", detail=sql_body[:160]))
        for rname in _SQL_CALL_RE.findall(sql_body):
            result.entities.append(EntityRecord(name=rname, kind="oracle_routine", source_path=path, start_line=line, end_line=line))
            result.edges.append(EdgeRecord(source=owner, relation="calls_sql", target=rname, source_path=path, line=line, confidence="parsed", detail=sql_body[:160]))

    if records or prog_m:
        result.inventory_items.append(
            InventoryItemRecord(
                platform="cobol",
                item_type="cobol_copybook" if Path(path).suffix.lower() == ".cpy" else "cobol_program",
                name=owner,
                source_path=path,
                start_line=1,
                attributes=json.dumps({"top_level_records": sorted(set(records))[:40]}, sort_keys=True),
            )
        )

    return result.deduplicate()
