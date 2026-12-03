"""Phase 4 — Unified cross-layer transaction tracing and billing/AR business-process maps."""
from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path
from typing import Any

from app.db import connect

_TRACE_RELATIONS = (
    # GKE & VM orchestration
    "routes_to",
    "selects_workload",
    "scales",
    "triggers",
    "depends_on",
    "uses_configmap",
    "uses_image",
    "runs_command",
    "runs_module",
    "entry_point",
    # C / Pro*C / Java / Python / COBOL / Shell / Perl / Tuxedo / WebLogic code & middleware flow
    "calls",
    "calls_indirect",
    "may_call",
    "jni_calls",
    "exposes_endpoint",
    "maps_table",
    "extends",
    "implements",
    "instantiates",
    "calls_tuxedo_service",
    "advertises_tuxedo_service",
    "uses_tuxedo_queue",
    "bridges_tuxedo_service",
    "bridges_tuxedo_domain",
    "belongs_to_group",
    "deployed_to",
    "uses_datasource",
    "connects_oracle",
    "copies_copybook",
    "sources_script",
    "runs_sql_script",
    # Pub/Sub async messaging
    "publishes_to",
    "consumes_from",
    "references_pubsub",
    "subscribes_to",
    "dead_letters_to",
    "pushes_to",
    # Oracle Exadata data & routine flow
    "exec_sql",
    "calls_sql",
    "calls_routine",
    "reads_table",
    "writes_table",
    "aliases",
    "references_table",
    "triggers_on",
    "scans_object",
    "contains",
)

# Notice: for Pub/Sub, `subscription --subscribes_to--> topic` points opposite to message delivery flow
# (topic -> subscription). When tracing downstream from a topic, we also follow incoming `subscribes_to`
# edges so messages flow naturally: Publisher -> Topic -> Subscription -> Consumer!
_LAYER_BY_KIND = {
    "k8s_deployment": "gke",
    "k8s_statefulset": "gke",
    "k8s_daemonset": "gke",
    "k8s_job": "gke",
    "k8s_cronjob": "gke",
    "k8s_pod": "gke",
    "k8s_service": "gke",
    "k8s_ingress": "gke",
    "k8s_configmap": "gke",
    "k8s_secret": "gke",
    "k8s_horizontalpodautoscaler": "gke",
    "helm_values": "gke",
    "container_image": "gke",
    "vm_instance": "vm",
    "systemd_service": "vm",
    "systemd_timer": "vm",
    "batch_job": "vm",
    "c_function": "code",
    "c_prototype": "code",
    "c_macro": "code",
    "c_global": "code",
    "struct": "code",
    "typedef": "code",
    "include": "code",
    "java_class": "code",
    "java_interface": "code",
    "java_enum": "code",
    "java_record": "code",
    "java_method": "code",
    "java_package": "code",
    "java_import": "code",
    "java_module": "code",
    "spring_config": "code",
    "http_endpoint": "code",
    "python_function": "code",
    "python_class": "code",
    "cobol_program": "code",
    "cobol_copybook": "code",
    "cobol_record": "code",
    "shell_script": "vm",
    "shell_function": "vm",
    "perl_script": "vm",
    "perl_sub": "vm",
    "tuxedo_server": "middleware",
    "tuxedo_service": "middleware",
    "tuxedo_group": "middleware",
    "fml_field": "middleware",
    "weblogic_domain": "middleware",
    "weblogic_app": "middleware",
    "weblogic_ejb": "middleware",
    "weblogic_datasource": "middleware",
    "weblogic_jms": "middleware",
    "pubsub_topic": "pubsub",
    "pubsub_subscription": "pubsub",
    "pubsub_resource": "pubsub",
    "oracle_object": "oracle",
    "oracle_routine": "oracle",
    "oracle_package": "oracle",
    "oracle_synonym": "oracle",
    "oracle_index": "oracle",
    "oracle_sequence": "oracle",
    "oracle_trigger": "oracle",
    "sql_reference": "oracle",
    "explain_plan": "oracle",
}


def _layer_for_entity(name: str, kind: str) -> str:
    if kind in _LAYER_BY_KIND:
        return _LAYER_BY_KIND[kind]
    low = name.lower()
    if low.endswith((".c", ".h", ".pc")):
        return "code"
    if "/topics/" in low or "/subscriptions/" in low:
        return "pubsub"
    if low.endswith((".service", ".timer")):
        return "vm"
    return "other"


def _aliases_for_name(name: str) -> set[str]:
    """Generate lookup aliases for cross-layer matching (short Pub/Sub name, unqualified Oracle name)."""
    aliases = {name}
    if "/" in name:
        aliases.add(name.rsplit("/", 1)[-1])
    if "." in name and not name.lower().endswith((".c", ".h", ".pc", ".service", ".timer", ".sql", ".yaml", ".json")):
        aliases.add(name.split(".", 1)[1])
    return {a for a in aliases if a}


def _format_evidence(source_path: str, line: int, confidence: str) -> str:
    loc = f"{source_path}:{line}" if line and line > 0 else source_path
    return f"{loc} [{confidence}]"


def _mermaid_id(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", label)
    if not cleaned or cleaned[0].isdigit():
        cleaned = "n_" + cleaned
    return cleaned[:48]


def _mermaid_label(label: str) -> str:
    return label.replace('"', "'")


def trace_transaction(
    start: str,
    direction: str = "both",
    max_hops: int = 4,
    limit: int = 120,
) -> dict[str, Any]:
    """Trace an evidence-backed transaction flow across GKE, VM, C/Pro*C, Pub/Sub, and Oracle."""
    term = start.strip()
    if not term:
        return {"error": "start symbol or resource is required"}

    direction = direction.lower()
    if direction not in ("downstream", "upstream", "both"):
        direction = "both"
    hops_cap = max(1, min(int(max_hops), 6))
    edge_cap = max(1, min(int(limit), 300))

    placeholders = ",".join("?" for _ in _TRACE_RELATIONS)

    with connect() as c:
        all_edges = [
            dict(r)
            for r in c.execute(
                f"SELECT source, relation, target, source_path, line, confidence, target_path, detail "
                f"FROM edges WHERE relation IN ({placeholders})",
                _TRACE_RELATIONS,
            ).fetchall()
        ]
        all_entities = [
            dict(r)
            for r in c.execute(
                "SELECT name, kind, source_path, start_line, end_line, signature FROM entities"
            ).fetchall()
        ]

    # Build normalized indexes for fast in-memory BFS
    ent_by_lower: dict[str, list[dict[str, Any]]] = {}
    for e in all_entities:
        for alias in _aliases_for_name(e["name"]):
            ent_by_lower.setdefault(alias.lower(), []).append(e)

    # Outgoing & incoming adjacency lists (keyed by lowercased canonical + aliases)
    out_adj: dict[str, list[dict[str, Any]]] = {}
    in_adj: dict[str, list[dict[str, Any]]] = {}
    for ed in all_edges:
        for s_alias in _aliases_for_name(ed["source"]):
            out_adj.setdefault(s_alias.lower(), []).append(ed)
        for t_alias in _aliases_for_name(ed["target"]):
            in_adj.setdefault(t_alias.lower(), []).append(ed)

    # Resolve seed nodes (exact match preferred, then alias/substring match)
    seeds: list[tuple[str, str]] = []  # (node_name, scoped_file_path_or_empty)
    exact_ents = [e for e in all_entities if e["name"].lower() == term.lower()]
    if exact_ents:
        for e in exact_ents[:6]:
            seeds.append((e["name"], e["source_path"] if e["name"] == "main" else ""))
    elif term.lower() in ent_by_lower:
        for e in ent_by_lower[term.lower()][:6]:
            seeds.append((e["name"], e["source_path"] if e["name"] == "main" else ""))
    else:
        like_ents = [e for e in all_entities if term.lower() in e["name"].lower()]
        if like_ents:
            seen_seed_names: set[str] = set()
            for e in like_ents:
                if e["name"] not in seen_seed_names:
                    seen_seed_names.add(e["name"])
                    seeds.append((e["name"], e["source_path"] if e["name"] == "main" else ""))
                if len(seeds) >= 6:
                    break
        else:
            # Allow tracing directly from edge endpoints (e.g. a C module filename like rating_worker.c)
            edge_matches = {
                ed["source"]
                for ed in all_edges
                if term.lower() in ed["source"].lower()
            } | {
                ed["target"]
                for ed in all_edges
                if term.lower() in ed["target"].lower()
            }
            for name in sorted(edge_matches)[:6]:
                seeds.append((name, ""))

    if not seeds:
        seeds = [(term, "")]

    steps: list[dict[str, Any]] = []
    seen_step_keys: set[tuple[str, str, str, str, int]] = set()
    involved_names: set[str] = {s[0] for s in seeds}

    def _add_step(ed: dict[str, Any], hop: int, flow_dir: str) -> bool:
        key = (ed["source"], ed["relation"], ed["target"], ed["source_path"], ed["line"] or 0)
        if key in seen_step_keys or len(steps) >= edge_cap:
            return False
        seen_step_keys.add(key)
        steps.append(
            {
                "hop": hop,
                "direction": flow_dir,
                "from": ed["source"],
                "relation": ed["relation"],
                "to": ed["target"],
                "source_path": ed["source_path"],
                "line": ed["line"] or 0,
                "target_path": ed["target_path"] or "",
                "confidence": ed["confidence"],
                "detail": ed["detail"] or "",
                "evidence": _format_evidence(ed["source_path"], ed["line"] or 0, ed["confidence"]),
            }
        )
        involved_names.add(ed["source"])
        involved_names.add(ed["target"])
        return True

    def _bfs(traverse_downstream: bool) -> None:
        flow_dir = "downstream" if traverse_downstream else "upstream"
        queue: deque[tuple[str, str, int]] = deque((n, sp, 0) for n, sp in seeds)
        visited: set[tuple[str, str]] = {(n.lower(), sp.lower()) for n, sp in seeds}

        while queue and len(steps) < edge_cap:
            curr, scoped_path, dist = queue.popleft()
            if dist >= hops_cap:
                continue

            curr_aliases = [a.lower() for a in _aliases_for_name(curr)]
            candidate_edges: list[tuple[dict[str, Any], str, str]] = []  # (edge, next_node, next_scope)

            if traverse_downstream:
                for al in curr_aliases:
                    for ed in out_adj.get(al, []):
                        # Prevent `main` collisions across different C binaries
                        if scoped_path and ed["source"] == "main" and ed["source_path"].lower() != scoped_path.lower():
                            continue
                        next_scope = ed["target_path"] if ed["target"] == "main" else ""
                        candidate_edges.append((ed, ed["target"], next_scope))
                    # Message delivery & HTTP endpoint bridges:
                    # 1. Topic <-subscribes_to- Subscription -> Consumer
                    # 2. HTTP Endpoint <-exposes_endpoint- Java Controller Method -> Service -> Oracle/PubSub
                    for ed in in_adj.get(al, []):
                        if ed["relation"] in ("subscribes_to", "consumes_from", "references_pubsub", "exposes_endpoint"):
                            if ed["relation"] in ("subscribes_to", "exposes_endpoint"):
                                candidate_edges.append((ed, ed["source"], ""))
                            elif "/subscriptions/" in ed["target"].lower():
                                candidate_edges.append((ed, ed["source"], ""))
            else:
                for al in curr_aliases:
                    for ed in in_adj.get(al, []):
                        if scoped_path and ed["target"] == "main" and ed["target_path"] and ed["target_path"].lower() != scoped_path.lower():
                            continue
                        next_scope = ed["source_path"] if ed["source"] == "main" else ""
                        candidate_edges.append((ed, ed["source"], next_scope))
                    # Reverse bridge when walking upstream from a consumer to its topic
                    for ed in out_adj.get(al, []):
                        if ed["relation"] == "subscribes_to":
                            candidate_edges.append((ed, ed["target"], ""))

            for ed, nxt, nxt_scope in candidate_edges:
                if len(steps) >= edge_cap:
                    break
                _add_step(ed, dist + 1, flow_dir)
                vkey = (nxt.lower(), nxt_scope.lower())
                if vkey not in visited:
                    visited.add(vkey)
                    queue.append((nxt, nxt_scope, dist + 1))

    if direction in ("downstream", "both"):
        _bfs(traverse_downstream=True)
    if direction in ("upstream", "both"):
        _bfs(traverse_downstream=False)

    # Group hydrated nodes by architectural layer
    layers: dict[str, list[dict[str, Any]]] = {
        "gke": [],
        "vm": [],
        "middleware": [],
        "code": [],
        "pubsub": [],
        "oracle": [],
        "other": [],
    }
    seen_layer_nodes: set[tuple[str, str, str]] = set()
    for name in sorted(involved_names):
        matched_ents = ent_by_lower.get(name.lower(), [])
        if matched_ents:
            for e in matched_ents[:3]:
                layer = _layer_for_entity(e["name"], e["kind"])
                nkey = (layer, e["name"], e["source_path"])
                if nkey in seen_layer_nodes:
                    continue
                seen_layer_nodes.add(nkey)
                layers[layer].append(
                    {
                        "name": e["name"],
                        "kind": e["kind"],
                        "source_path": e["source_path"],
                        "start_line": e["start_line"],
                        "end_line": e["end_line"],
                        "signature": e["signature"],
                    }
                )
        else:
            layer = _layer_for_entity(name, "")
            nkey = (layer, name, "")
            if nkey not in seen_layer_nodes:
                seen_layer_nodes.add(nkey)
                layers[layer].append({"name": name, "kind": "unindexed_reference", "source_path": ""})

    # Confidence summary and explicit evidence gaps
    conf_summary: dict[str, int] = {}
    unresolved_targets: list[str] = []
    ambiguous_edges: list[str] = []
    for s in steps:
        conf = s["confidence"]
        conf_summary[conf] = conf_summary.get(conf, 0) + 1
        if conf == "ambiguous":
            ambiguous_edges.append(f"{s['from']} -[{s['relation']}]-> {s['to']} ({s['evidence']})")
        elif not s["target_path"] and s["relation"] in ("calls", "exec_sql", "calls_sql", "reads_table", "writes_table", "publishes_to", "consumes_from", "subscribes_to"):
            unresolved_targets.append(f"{s['to']} (referenced from {s['from']} at {s['evidence']})")

    gaps: list[str] = []
    if unresolved_targets:
        gaps.append(
            f"{len(unresolved_targets)} target(s) are not yet resolved to an indexed local definition: "
            + "; ".join(unresolved_targets[:5])
        )
    if ambiguous_edges:
        gaps.append(
            f"{len(ambiguous_edges)} ambiguous edge(s) require manual or compile_commands.json disambiguation: "
            + "; ".join(ambiguous_edges[:3])
        )

    return {
        "seeds": [s[0] for s in seeds],
        "direction": direction,
        "max_hops": hops_cap,
        "layers": {k: v for k, v in layers.items() if v},
        "steps": steps,
        "confidence_summary": conf_summary,
        "gaps": gaps,
    }


def build_process_map(query: str = "", limit: int = 80) -> dict[str, Any]:
    """Build a billing/AR business-process map across GKE, VM, C/Pro*C, Pub/Sub, and Oracle."""
    q = query.strip().lower()
    cap = max(1, min(int(limit), 150))

    with connect() as c:
        entry_rows = c.execute(
            "SELECT platform, item_type, name, namespace_or_schema, source_path, start_line, attributes "
            "FROM inventory_items "
            "WHERE item_type IN ('Deployment', 'StatefulSet', 'CronJob', 'HelmValues', 'systemd_timer', 'systemd_service', 'batch_job') "
            "ORDER BY platform, item_type, name"
        ).fetchall()

        pubsub_subs = c.execute(
            "SELECT name, namespace_or_schema, source_path, attributes "
            "FROM inventory_items WHERE item_type = 'pubsub_subscription' ORDER BY name"
        ).fetchall()

        xplan_rows = c.execute(
            "SELECT name, source_path, attributes "
            "FROM inventory_items WHERE item_type = 'explain_plan' ORDER BY name"
        ).fetchall()

    flows: list[dict[str, Any]] = []
    mermaid_edges: list[str] = []
    seen_mermaid: set[str] = set()

    for row in entry_rows:
        if len(flows) >= cap:
            break
        name = row["name"]
        trace = trace_transaction(name, direction="downstream", max_hops=4, limit=40)
        layers = trace.get("layers", {})
        steps = trace.get("steps", [])

        if q:
            haystack = " ".join(
                [name, row["item_type"], row["source_path"]]
                + [s["from"] + " " + s["to"] for s in steps]
            ).lower()
            if q not in haystack:
                continue

        flow_entry = {
            "entry": name,
            "platform": row["platform"],
            "item_type": row["item_type"],
            "namespace": row["namespace_or_schema"],
            "source": f"{row['source_path']}:{row['start_line'] or 1}",
            "code_symbols": sorted({n["name"] for n in layers.get("code", [])}),
            "pubsub_resources": sorted({n["name"] for n in layers.get("pubsub", [])}),
            "oracle_objects": sorted({n["name"] for n in layers.get("oracle", [])}),
            "confidence_summary": trace.get("confidence_summary", {}),
            "step_count": len(steps),
            "steps": steps[:20],
        }
        flows.append(flow_entry)

        for s in steps[:12]:
            src_id = _mermaid_id(s["from"])
            dst_id = _mermaid_id(s["to"])
            rel = s["relation"]
            m_line = f'    {src_id}["{_mermaid_label(s["from"])}"] -->|{rel}| {dst_id}["{_mermaid_label(s["to"])}"]'
            if m_line not in seen_mermaid:
                seen_mermaid.add(m_line)
                mermaid_edges.append(m_line)

    messaging_topology: list[dict[str, Any]] = []
    for r in pubsub_subs:
        attrs = json.loads(r["attributes"] or "{}")
        if q and q not in (r["name"] + " " + json.dumps(attrs)).lower():
            continue
        messaging_topology.append(
            {
                "subscription": r["name"],
                "topic": attrs.get("topic", ""),
                "dead_letter_topic": attrs.get("dead_letter_topic", ""),
                "max_delivery_attempts": attrs.get("max_delivery_attempts"),
                "push_endpoint": attrs.get("push_endpoint", ""),
                "source_path": r["source_path"],
            }
        )

    oracle_alerts: list[dict[str, Any]] = []
    for r in xplan_rows:
        attrs = json.loads(r["attributes"] or "{}")
        fts = attrs.get("full_table_scans") or []
        if q and q not in (r["name"] + " " + " ".join(fts)).lower():
            continue
        oracle_alerts.append(
            {
                "plan": r["name"],
                "max_cost": attrs.get("max_cost", 0),
                "full_table_scans": fts,
                "scanned_objects": attrs.get("scanned_objects", []),
                "source_path": r["source_path"],
            }
        )

    mermaid = "flowchart LR\n" + "\n".join(mermaid_edges[:60]) if mermaid_edges else "flowchart LR\n    empty[No cross-layer edges indexed yet]"

    return {
        "query": query,
        "flow_count": len(flows),
        "flows": flows,
        "messaging_topology": messaging_topology,
        "oracle_plan_alerts": oracle_alerts,
        "mermaid": mermaid,
    }
