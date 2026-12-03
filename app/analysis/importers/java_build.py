"""Offline Java build (Maven pom.xml, Gradle) and Spring Boot application config importer."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import yaml

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult, InventoryItemRecord

_SENSITIVE_KEY_RE = re.compile(r"(password|passwd|secret|token|apikey|api_key|private_key|credential|keystore)", re.I)
_PUBSUB_PATH_RE = re.compile(
    r"\b(projects/[^/\s\"']+/topics/[\w.-]+|projects/[^/\s\"']+/subscriptions/[\w.-]+)\b",
    re.I,
)
_ORACLE_JDBC_RE = re.compile(r"jdbc:oracle:thin:@(?://)?([^:/\s]+(?::\d+)?[/:][\w.-]+)", re.I)


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, tag_name: str) -> str:
    for child in elem:
        if _strip_ns(child.tag) == tag_name and child.text:
            return child.text.strip()
    return ""


def import_maven_pom(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return result

    if _strip_ns(root.tag) != "project":
        return result

    artifact_id = _child_text(root, "artifactId") or Path(path).parent.name
    group_id = _child_text(root, "groupId")
    version = _child_text(root, "version")
    packaging = _child_text(root, "packaging") or "jar"

    # Extract java version property if present
    java_version = ""
    for child in root:
        if _strip_ns(child.tag) == "properties":
            for prop in child:
                pname = _strip_ns(prop.tag)
                if pname in ("java.version", "maven.compiler.release", "maven.compiler.source") and prop.text:
                    java_version = prop.text.strip()
                    break

    deps: list[str] = []
    for child in root:
        if _strip_ns(child.tag) == "dependencies":
            for dep in child:
                if _strip_ns(dep.tag) == "dependency":
                    dg = _child_text(dep, "groupId")
                    da = _child_text(dep, "artifactId")
                    if da:
                        deps.append(f"{dg}:{da}" if dg else da)

    attrs = {
        "build_tool": "maven",
        "group_id": group_id,
        "artifact_id": artifact_id,
        "version": version,
        "packaging": packaging,
        "java_version": java_version,
        "dependencies": sorted(set(deps))[:80],
    }

    result.entities.append(
        EntityRecord(
            name=artifact_id,
            kind="java_module",
            source_path=path,
            start_line=1,
            end_line=1,
            signature=f"maven:{group_id}:{artifact_id}:{version}",
        )
    )
    result.inventory_items.append(
        InventoryItemRecord(
            platform="java",
            item_type="java_module",
            name=artifact_id,
            namespace_or_schema=group_id,
            source_path=path,
            start_line=1,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )
    return result.deduplicate()


def import_gradle(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    mod_name = Path(path).parent.name
    name_m = re.search(r'rootProject\.name\s*=\s*["\']([^"\']+)["\']', content)
    if name_m:
        mod_name = name_m.group(1)

    java_ver_m = re.search(r"(?:sourceCompatibility|JavaLanguageVersion\.of)\s*[=(]\s*['\"]?(\d+)", content)
    java_version = java_ver_m.group(1) if java_ver_m else ""
    deps = sorted(set(re.findall(r'["\']([A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?)["\']', content)))[:80]

    attrs = {
        "build_tool": "gradle",
        "java_version": java_version,
        "dependencies": deps,
    }
    result.entities.append(
        EntityRecord(name=mod_name, kind="java_module", source_path=path, start_line=1, end_line=1, signature=f"gradle:{mod_name}")
    )
    result.inventory_items.append(
        InventoryItemRecord(
            platform="java",
            item_type="java_module",
            name=mod_name,
            source_path=path,
            start_line=1,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )
    return result.deduplicate()


def _flatten_yaml(obj: Any, prefix: str = "") -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            full_k = f"{prefix}.{k}" if prefix else str(k)
            pairs.extend(_flatten_yaml(v, full_k))
    elif isinstance(obj, (str, int, float, bool)):
        pairs.append((prefix, str(obj)))
    return pairs


def import_spring_config(content: str, kind: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    fname = Path(path).name.lower()
    is_app_cfg = fname.startswith("application") or kind == "properties"
    if not is_app_cfg:
        return result

    pairs: list[tuple[str, str, int]] = []
    if kind == "properties":
        for lineno, raw in enumerate(content.splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith(("#", "!")):
                continue
            if "=" in line:
                k, _, v = line.partition("=")
                pairs.append((k.strip(), v.strip(), lineno))
            elif ":" in line:
                k, _, v = line.partition(":")
                pairs.append((k.strip(), v.strip(), lineno))
    elif kind == "yaml":
        try:
            doc = yaml.safe_load(content)
        except yaml.YAMLError:
            return result
        if not isinstance(doc, dict):
            return result
        if not any(k in doc for k in ("spring", "server", "management", "pubsub", "datasource", "billing")):
            return result
        for k, v in _flatten_yaml(doc):
            pairs.append((k, v, 1))
    else:
        return result

    if not pairs:
        return result

    app_name = ""
    server_port = ""
    oracle_targets: list[str] = []
    pubsub_refs: list[str] = []
    safe_keys: list[str] = []

    for k, v, lineno in pairs:
        if _SENSITIVE_KEY_RE.search(k):
            continue
        safe_keys.append(k)
        lk = k.lower()
        if lk == "spring.application.name":
            app_name = v
        elif lk == "server.port":
            server_port = v
        for m in _ORACLE_JDBC_RE.findall(v):
            oracle_targets.append(m)
        for ps in _PUBSUB_PATH_RE.findall(v):
            pubsub_refs.append(ps)
            result.edges.append(
                EdgeRecord(
                    source=app_name or Path(path).stem,
                    relation="references_pubsub",
                    target=ps,
                    source_path=path,
                    line=lineno,
                    confidence="parsed",
                    detail=k,
                )
            )

    cfg_name = app_name or Path(path).stem
    attrs = {
        "application_name": app_name,
        "server_port": server_port,
        "oracle_jdbc_targets": sorted(set(oracle_targets)),
        "pubsub_refs": sorted(set(pubsub_refs)),
        "property_count": len(safe_keys),
    }

    result.entities.append(
        EntityRecord(name=cfg_name, kind="spring_config", source_path=path, start_line=1, end_line=1, signature=f"SpringConfig/{cfg_name}")
    )
    result.inventory_items.append(
        InventoryItemRecord(
            platform="java",
            item_type="spring_config",
            name=cfg_name,
            source_path=path,
            start_line=1,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )
    return result.deduplicate()
