"""Offline Compute Engine VM inventory, systemd unit, and batch/cron importer."""
from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

import yaml

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult, InventoryItemRecord

_SENSITIVE_KEY_RE = re.compile(r"(password|passwd|secret|token|apikey|api_key|private_key|ssh-keys)", re.I)
_CRON_LINE_RE = re.compile(
    r"^\s*(?P<sched>(?:@(?:reboot|yearly|annually|monthly|weekly|daily|midnight|hourly))|"
    r"(?:[\d*/,-]+\s+[\d*/,-]+\s+[\d*/,-]+\s+[\d*/,-]+\s+[\d*/,-]+))\s+(?P<cmd>.+?)\s*$"
)
_UNIT_SECTION_RE = re.compile(r"^\s*\[([A-Za-z0-9_-]+)\]\s*$")


def _extract_binary(command_str: str) -> str:
    cleaned = command_str.strip().lstrip("-+@!:")
    if not cleaned:
        return ""
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = cleaned.split()
    if not tokens:
        return ""
    # Skip leading env assignments or common wrappers like /usr/bin/env
    idx = 0
    while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("/"):
        idx += 1
    if idx < len(tokens) and Path(tokens[idx]).name == "env":
        idx += 1
    if idx >= len(tokens):
        return ""
    return Path(tokens[idx]).name


def _import_systemd(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    unit_name = Path(path).name
    is_timer = unit_name.lower().endswith(".timer")
    item_type = "systemd_timer" if is_timer else "systemd_service"

    sections: dict[str, dict[str, list[str]]] = {}
    current = ""
    for lineno, raw in enumerate(content.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        sec_m = _UNIT_SECTION_RE.match(line)
        if sec_m:
            current = sec_m.group(1)
            sections.setdefault(current, {})
            continue
        if current and "=" in line:
            k, _, v = line.partition("=")
            key = k.strip()
            val = v.strip()
            sections[current].setdefault(key, []).append(val)

            if key in ("ExecStart", "ExecStartPre", "ExecReload"):
                binary = _extract_binary(val)
                if binary:
                    result.edges.append(
                        EdgeRecord(
                            source=unit_name,
                            relation="runs_command",
                            target=binary,
                            source_path=path,
                            line=lineno,
                            confidence="parsed",
                            detail=val[:160],
                        )
                    )
            elif key in ("After", "Requires", "Wants", "BindsTo"):
                for dep in val.split():
                    result.edges.append(
                        EdgeRecord(
                            source=unit_name,
                            relation="depends_on",
                            target=dep,
                            source_path=path,
                            line=lineno,
                            confidence="parsed",
                            detail=key,
                        )
                    )
            elif key == "EnvironmentFile":
                env_file = val.lstrip("-")
                if env_file:
                    result.edges.append(
                        EdgeRecord(
                            source=unit_name,
                            relation="uses_env_file",
                            target=env_file,
                            source_path=path,
                            line=lineno,
                            confidence="parsed",
                        )
                    )
            elif is_timer and key == "Unit":
                result.edges.append(
                    EdgeRecord(
                        source=unit_name,
                        relation="triggers",
                        target=val,
                        source_path=path,
                        line=lineno,
                        confidence="parsed",
                    )
                )

    # Implicit systemd timer target: foo.timer triggers foo.service if Unit= not explicitly set
    if is_timer and not sections.get("Timer", {}).get("Unit"):
        implicit_svc = f"{Path(unit_name).stem}.service"
        result.edges.append(
            EdgeRecord(
                source=unit_name,
                relation="triggers",
                target=implicit_svc,
                source_path=path,
                line=1,
                confidence="parsed",
                detail="implicit_timer_target",
            )
        )

    unit_sec = sections.get("Unit", {})
    svc_sec = sections.get("Service", {})
    timer_sec = sections.get("Timer", {})

    # Keep only non-sensitive environment variable names
    env_keys: list[str] = []
    for raw_env in svc_sec.get("Environment", []):
        for pair in shlex.split(raw_env):
            ek = pair.split("=", 1)[0]
            if ek:
                env_keys.append(ek)

    attrs: dict[str, Any] = {
        "description": " ".join(unit_sec.get("Description", [])),
        "user": (svc_sec.get("User") or [""])[0],
        "working_directory": (svc_sec.get("WorkingDirectory") or [""])[0],
        "exec_start": svc_sec.get("ExecStart", []),
        "environment_keys": sorted(set(env_keys)),
        "on_calendar": timer_sec.get("OnCalendar", []),
        "restart": (svc_sec.get("Restart") or [""])[0],
    }

    result.entities.append(
        EntityRecord(
            name=unit_name,
            kind=item_type,
            source_path=path,
            start_line=1,
            end_line=1,
            signature=attrs["description"] or unit_name,
        )
    )
    result.inventory_items.append(
        InventoryItemRecord(
            platform="vm",
            item_type=item_type,
            name=unit_name,
            source_path=path,
            start_line=1,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )
    return result.deduplicate()


def _import_cron(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    fname = Path(path).name
    for lineno, raw in enumerate(content.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _CRON_LINE_RE.match(stripped)
        if not m:
            continue
        sched = m.group("sched")
        cmd = m.group("cmd")
        binary = _extract_binary(cmd)
        job_name = f"{fname}:{binary or f'line_{lineno}'}"
        result.entities.append(
            EntityRecord(
                name=job_name,
                kind="batch_job",
                source_path=path,
                start_line=lineno,
                end_line=lineno,
                signature=f"{sched} {cmd[:120]}",
            )
        )
        if binary:
            result.edges.append(
                EdgeRecord(
                    source=job_name,
                    relation="runs_command",
                    target=binary,
                    source_path=path,
                    line=lineno,
                    confidence="parsed",
                    detail=sched,
                )
            )
        result.inventory_items.append(
            InventoryItemRecord(
                platform="vm",
                item_type="batch_job",
                name=job_name,
                source_path=path,
                start_line=lineno,
                attributes=json.dumps({"schedule": sched, "command": cmd[:240], "binary": binary}, sort_keys=True),
            )
        )
    return result.deduplicate()


def _is_vm_instance_dict(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if "name" not in obj:
        return False
    vm_markers = {"machineType", "machine_type", "zone", "networkInterfaces", "disks", "serviceAccounts"}
    return len(vm_markers.intersection(obj.keys())) >= 2


def _short_gcp_segment(val: Any) -> str:
    s = str(val or "").strip()
    return s.rsplit("/", 1)[-1] if "/" in s else s


def _import_vm_inventory_structured(content: str, kind: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    try:
        if kind == "json":
            parsed = json.loads(content)
            docs = [parsed]
        else:
            docs = [d for d in yaml.safe_load_all(content) if d is not None]
    except (yaml.YAMLError, json.JSONDecodeError):
        return result

    candidates: list[dict[str, Any]] = []
    for doc in docs:
        if isinstance(doc, list):
            candidates.extend(x for x in doc if _is_vm_instance_dict(x))
        elif isinstance(doc, dict):
            if _is_vm_instance_dict(doc):
                candidates.append(doc)
            else:
                for key in ("instances", "vms", "items"):
                    sub = doc.get(key)
                    if isinstance(sub, list):
                        candidates.extend(x for x in sub if _is_vm_instance_dict(x))

    for vm in candidates:
        name = str(vm["name"]).strip()
        zone = _short_gcp_segment(vm.get("zone", ""))
        machine_type = _short_gcp_segment(vm.get("machineType") or vm.get("machine_type", ""))
        status = str(vm.get("status", ""))
        labels = vm.get("labels") if isinstance(vm.get("labels"), dict) else {}
        tags_raw = vm.get("tags")
        tags = tags_raw.get("items", []) if isinstance(tags_raw, dict) else (tags_raw if isinstance(tags_raw, list) else [])

        service_accounts: list[str] = []
        for sa in vm.get("serviceAccounts") or []:
            if isinstance(sa, dict) and sa.get("email"):
                service_accounts.append(str(sa["email"]))
            elif isinstance(sa, str):
                service_accounts.append(sa)

        metadata_keys: list[str] = []
        meta = vm.get("metadata")
        if isinstance(meta, dict):
            if isinstance(meta.get("items"), list):
                for item in meta["items"]:
                    if isinstance(item, dict) and item.get("key") and not _SENSITIVE_KEY_RE.search(str(item["key"])):
                        metadata_keys.append(str(item["key"]))
            else:
                metadata_keys.extend(str(k) for k in meta.keys() if not _SENSITIVE_KEY_RE.search(str(k)))

        attrs = {
            "zone": zone,
            "machine_type": machine_type,
            "status": status,
            "labels": labels,
            "tags": tags,
            "service_accounts": service_accounts,
            "metadata_keys": sorted(set(metadata_keys)),
        }

        result.entities.append(
            EntityRecord(
                name=name,
                kind="vm_instance",
                source_path=path,
                start_line=1,
                end_line=1,
                signature=f"{name} ({machine_type} @ {zone})",
            )
        )
        for sa_email in service_accounts:
            result.edges.append(
                EdgeRecord(
                    source=name,
                    relation="uses_service_account",
                    target=sa_email,
                    source_path=path,
                    line=1,
                    confidence="parsed",
                )
            )
        result.inventory_items.append(
            InventoryItemRecord(
                platform="vm",
                item_type="vm_instance",
                name=name,
                namespace_or_schema=zone,
                source_path=path,
                start_line=1,
                attributes=json.dumps(attrs, sort_keys=True),
            )
        )

    return result.deduplicate()


def import_vm(content: str, kind: str, path: str) -> ExtractionResult:
    if kind == "systemd_unit":
        return _import_systemd(content, path)
    if kind == "cron":
        return _import_cron(content, path)
    if kind in ("yaml", "json"):
        return _import_vm_inventory_structured(content, kind, path)
    return ExtractionResult()
