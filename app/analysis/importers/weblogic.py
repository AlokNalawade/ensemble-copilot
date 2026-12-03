"""Offline Oracle WebLogic XML configuration importer (config.xml, JDBC, JMS, WTC, web/EJB)."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult, InventoryItemRecord

_ORACLE_URL_RE = re.compile(r"jdbc:oracle:thin:@(?://)?([^:/\s]+(?::\d+)?[/:][\w.-]+)", re.I)


def _tag(elem: ET.Element) -> str:
    return elem.tag.rsplit("}", 1)[-1] if "}" in elem.tag else elem.tag


def _child_text(elem: ET.Element, name: str) -> str:
    for c in elem:
        if _tag(c) == name and c.text:
            return c.text.strip()
    return ""


def _children(elem: ET.Element, name: str) -> list[ET.Element]:
    return [c for c in elem if _tag(c) == name]


def import_weblogic_xml(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return result

    root_tag = _tag(root)
    fname = Path(path).name

    # 1. Domain config.xml
    if root_tag == "domain":
        domain_name = _child_text(root, "name") or Path(path).parent.name
        servers = [_child_text(s, "name") for s in _children(root, "server") if _child_text(s, "name")]
        clusters = [_child_text(cl, "name") for cl in _children(root, "cluster") if _child_text(cl, "name")]

        result.entities.append(EntityRecord(name=domain_name, kind="weblogic_domain", source_path=path, start_line=1, end_line=1, signature=f"WebLogicDomain/{domain_name}"))
        result.inventory_items.append(
            InventoryItemRecord(
                platform="weblogic",
                item_type="weblogic_domain",
                name=domain_name,
                source_path=path,
                start_line=1,
                attributes=json.dumps({"servers": servers, "clusters": clusters}, sort_keys=True),
            )
        )

        for app_el in _children(root, "app-deployment"):
            app_name = _child_text(app_el, "name")
            target = _child_text(app_el, "target")
            src_path = _child_text(app_el, "source-path")
            if app_name:
                result.entities.append(EntityRecord(name=app_name, kind="weblogic_app", source_path=path, start_line=1, end_line=1, signature=f"WebLogicApp/{app_name}"))
                if target:
                    result.edges.append(EdgeRecord(source=app_name, relation="deployed_to", target=target, source_path=path, line=1, confidence="parsed"))
                result.inventory_items.append(
                    InventoryItemRecord(
                        platform="weblogic",
                        item_type="weblogic_app",
                        name=app_name,
                        namespace_or_schema=domain_name,
                        source_path=path,
                        start_line=1,
                        attributes=json.dumps({"target": target, "source_path": src_path}, sort_keys=True),
                    )
                )

        # WTC (WebLogic Tuxedo Connector) imports/exports inside config.xml
        for wtc in _children(root, "wtc-server"):
            wtc_name = _child_text(wtc, "name") or "wtc-server"
            for imp in _children(wtc, "wtc-import"):
                svc = _child_text(imp, "resource-name") or _child_text(imp, "name")
                remote = _child_text(imp, "remote-access-point-list")
                if svc:
                    result.edges.append(EdgeRecord(source=wtc_name, relation="bridges_tuxedo_service", target=svc, source_path=path, line=1, confidence="parsed", detail=f"wtc_import:{remote}"))
                    result.inventory_items.append(
                        InventoryItemRecord(
                            platform="weblogic",
                            item_type="weblogic_wtc_import",
                            name=svc,
                            namespace_or_schema=wtc_name,
                            source_path=path,
                            start_line=1,
                            attributes=json.dumps({"remote_access_point": remote}, sort_keys=True),
                        )
                    )
            for exp in _children(wtc, "wtc-export"):
                svc = _child_text(exp, "resource-name") or _child_text(exp, "name")
                ejb = _child_text(exp, "ejb-name")
                if svc:
                    result.edges.append(EdgeRecord(source=svc, relation="routes_to", target=ejb or wtc_name, source_path=path, line=1, confidence="parsed", detail="wtc_export"))

    # 2. JDBC DataSource (*-jdbc.xml)
    elif root_tag == "jdbc-data-source":
        ds_name = _child_text(root, "name") or Path(path).stem
        jndi_names: list[str] = []
        oracle_target = ""
        for el in root.iter():
            t = _tag(el)
            if t == "jndi-name" and el.text:
                jndi_names.append(el.text.strip())
            elif t == "url" and el.text:
                m = _ORACLE_URL_RE.search(el.text)
                oracle_target = m.group(1) if m else el.text.strip()[:120]

        result.entities.append(EntityRecord(name=ds_name, kind="weblogic_datasource", source_path=path, start_line=1, end_line=1, signature=f"JDBC/{ds_name}"))
        if oracle_target:
            result.edges.append(EdgeRecord(source=ds_name, relation="connects_oracle", target=oracle_target, source_path=path, line=1, confidence="parsed"))
        result.inventory_items.append(
            InventoryItemRecord(
                platform="weblogic",
                item_type="weblogic_datasource",
                name=ds_name,
                source_path=path,
                start_line=1,
                attributes=json.dumps({"jndi_names": sorted(set(jndi_names)), "oracle_target": oracle_target}, sort_keys=True),
            )
        )

    # 3. JMS Module (*-jms.xml)
    elif root_tag == "weblogic-jms":
        for el in root.iter():
            t = _tag(el)
            if t in ("queue", "topic", "uniform-distributed-queue", "uniform-distributed-topic"):
                qname = el.attrib.get("name") or _child_text(el, "name")
                jndi = _child_text(el, "jndi-name")
                if qname:
                    result.entities.append(EntityRecord(name=qname, kind="weblogic_jms", source_path=path, start_line=1, end_line=1, signature=f"JMS {t}: {qname}"))
                    result.inventory_items.append(
                        InventoryItemRecord(
                            platform="weblogic",
                            item_type=f"jms_{t.replace('-', '_')}",
                            name=qname,
                            source_path=path,
                            start_line=1,
                            attributes=json.dumps({"jndi_name": jndi, "module": fname}, sort_keys=True),
                        )
                    )

    # 4. weblogic.xml / weblogic-ejb-jar.xml
    elif root_tag in ("weblogic-web-app", "weblogic-ejb-jar"):
        app_id = _child_text(root, "context-root") or Path(path).parent.name
        ejbs: list[dict[str, str]] = []
        res_refs: list[str] = []
        for el in root.iter():
            t = _tag(el)
            if t == "weblogic-enterprise-bean":
                ename = _child_text(el, "ejb-name")
                jndi = _child_text(el, "jndi-name")
                if ename:
                    ejbs.append({"ejb_name": ename, "jndi_name": jndi})
                    result.entities.append(EntityRecord(name=ename, kind="weblogic_ejb", source_path=path, start_line=1, end_line=1, signature=f"EJB {ename} ({jndi})"))
            elif t == "resource-description":
                jndi = _child_text(el, "jndi-name")
                if jndi:
                    res_refs.append(jndi)
                    result.edges.append(EdgeRecord(source=app_id, relation="uses_datasource", target=jndi, source_path=path, line=1, confidence="parsed"))

        result.inventory_items.append(
            InventoryItemRecord(
                platform="weblogic",
                item_type=root_tag.replace("-", "_"),
                name=app_id,
                source_path=path,
                start_line=1,
                attributes=json.dumps({"ejbs": ejbs, "resource_refs": sorted(set(res_refs))}, sort_keys=True),
            )
        )

    return result.deduplicate()
