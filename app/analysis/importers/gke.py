"""Offline GKE / Kubernetes manifest & Helm values importer."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult, InventoryItemRecord

_WORKLOAD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Pod"}
_SENSITIVE_KEY_RE = re.compile(r"(password|passwd|secret|token|apikey|api_key|private_key|credential)", re.I)
_PUBSUB_PATH_RE = re.compile(
    r"\b(projects/[^/\s\"']+/topics/[\w.-]+|projects/[^/\s\"']+/subscriptions/[\w.-]+)\b",
    re.I,
)
_PUBSUB_ENV_NAME_RE = re.compile(r"(pubsub|topic|subscription|sub_name|dlq)", re.I)


def _find_line(content: str, needle: str) -> int:
    if not needle:
        return 1
    for idx, line in enumerate(content.splitlines(), start=1):
        if needle in line:
            return idx
    return 1


def _load_structured_docs(content: str, kind: str) -> list[Any]:
    try:
        if kind == "json":
            parsed = json.loads(content)
            return [parsed] if parsed is not None else []
        return [doc for doc in yaml.safe_load_all(content) if doc is not None]
    except (yaml.YAMLError, json.JSONDecodeError):
        return []


def _expand_k8s_objects(docs: list[Any]) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") == "List" and isinstance(doc.get("items"), list):
            for item in doc["items"]:
                if isinstance(item, dict) and item.get("kind") and item.get("apiVersion"):
                    objects.append(item)
        elif doc.get("kind") and doc.get("apiVersion"):
            objects.append(doc)
    return objects


def _extract_pod_spec(obj: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    k = obj.get("kind", "")
    spec = obj.get("spec") or {}
    if not isinstance(spec, dict):
        return {}, {}
    if k == "CronJob":
        job_tpl = (spec.get("jobTemplate") or {}).get("spec") or {}
        pod_tpl = job_tpl.get("template") or {}
        return (pod_tpl.get("spec") or {}), ((pod_tpl.get("metadata") or {}).get("labels") or {})
    if k == "Pod":
        return spec, ((obj.get("metadata") or {}).get("labels") or {})
    pod_tpl = spec.get("template") or {}
    return (pod_tpl.get("spec") or {}), ((pod_tpl.get("metadata") or {}).get("labels") or {})


def _parse_k8s_object(obj: dict[str, Any], content: str, path: str, result: ExtractionResult) -> None:
    k = str(obj.get("kind", "")).strip()
    meta = obj.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    name = str(meta.get("name", "")).strip()
    if not k or not name:
        return

    namespace = str(meta.get("namespace", "") or "default").strip()
    labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
    line = _find_line(content, name)

    result.entities.append(
        EntityRecord(
            name=name,
            kind=f"k8s_{k.lower()}",
            source_path=path,
            start_line=line,
            end_line=line,
            signature=f"{k}/{namespace}/{name}",
            detail=json.dumps({"kind": k, "namespace": namespace, "apiVersion": obj.get("apiVersion", "")}),
        )
    )

    attrs: dict[str, Any] = {
        "apiVersion": obj.get("apiVersion", ""),
        "labels": labels,
    }

    if k in _WORKLOAD_KINDS:
        spec = obj.get("spec") or {}
        if k == "CronJob" and isinstance(spec, dict) and spec.get("schedule"):
            attrs["schedule"] = str(spec["schedule"])
        if isinstance(spec, dict) and spec.get("replicas") is not None:
            attrs["replicas"] = spec["replicas"]

        pod_spec, pod_labels = _extract_pod_spec(obj)
        attrs["pod_labels"] = pod_labels
        sa = pod_spec.get("serviceAccountName") or pod_spec.get("serviceAccount")
        if sa:
            attrs["service_account"] = str(sa)
            result.edges.append(
                EdgeRecord(
                    source=name,
                    relation="uses_service_account",
                    target=str(sa),
                    source_path=path,
                    line=line,
                    confidence="parsed",
                )
            )

        images: list[str] = []
        configmaps: list[str] = []
        secret_refs: list[str] = []
        pubsub_refs: list[str] = []
        commands: list[str] = []

        containers = list(pod_spec.get("initContainers") or []) + list(pod_spec.get("containers") or [])
        for ctr in containers:
            if not isinstance(ctr, dict):
                continue
            img = ctr.get("image")
            if img:
                img_s = str(img)
                images.append(img_s)
                result.entities.append(
                    EntityRecord(
                        name=img_s,
                        kind="container_image",
                        source_path=path,
                        start_line=_find_line(content, img_s),
                        end_line=_find_line(content, img_s),
                    )
                )
                result.edges.append(
                    EdgeRecord(
                        source=name,
                        relation="uses_image",
                        target=img_s,
                        source_path=path,
                        line=_find_line(content, img_s),
                        confidence="parsed",
                    )
                )

            cmd = ctr.get("command")
            if isinstance(cmd, list) and cmd:
                bin_name = Path(str(cmd[0])).name
                if bin_name:
                    commands.append(" ".join(str(x) for x in cmd[:6]))
                    result.edges.append(
                        EdgeRecord(
                            source=name,
                            relation="runs_command",
                            target=bin_name,
                            source_path=path,
                            line=line,
                            confidence="parsed",
                        )
                    )

            for ef in ctr.get("envFrom") or []:
                if not isinstance(ef, dict):
                    continue
                cm = (ef.get("configMapRef") or {}).get("name")
                if cm:
                    configmaps.append(str(cm))
                    result.edges.append(
                        EdgeRecord(
                            source=name,
                            relation="uses_configmap",
                            target=str(cm),
                            source_path=path,
                            line=line,
                            confidence="parsed",
                        )
                    )
                sec = (ef.get("secretRef") or {}).get("name")
                if sec:
                    secret_refs.append(str(sec))
                    result.edges.append(
                        EdgeRecord(
                            source=name,
                            relation="uses_secret_ref",
                            target=str(sec),
                            source_path=path,
                            line=line,
                            confidence="parsed",
                        )
                    )

            for env in ctr.get("env") or []:
                if not isinstance(env, dict):
                    continue
                ekey = str(env.get("name", ""))
                eval_raw = env.get("value")
                vfrom = env.get("valueFrom") if isinstance(env.get("valueFrom"), dict) else {}
                cm_key_ref = vfrom.get("configMapKeyRef") or {}
                sec_key_ref = vfrom.get("secretKeyRef") or {}
                if cm_key_ref.get("name"):
                    cm_name = str(cm_key_ref["name"])
                    configmaps.append(cm_name)
                    result.edges.append(
                        EdgeRecord(
                            source=name,
                            relation="uses_configmap",
                            target=cm_name,
                            source_path=path,
                            line=line,
                            confidence="parsed",
                        )
                    )
                if sec_key_ref.get("name"):
                    sec_name = str(sec_key_ref["name"])
                    secret_refs.append(sec_name)
                    result.edges.append(
                        EdgeRecord(
                            source=name,
                            relation="uses_secret_ref",
                            target=sec_name,
                            source_path=path,
                            line=line,
                            confidence="parsed",
                        )
                    )
                if isinstance(eval_raw, str) and not _SENSITIVE_KEY_RE.search(ekey):
                    for ps_match in _PUBSUB_PATH_RE.findall(eval_raw):
                        pubsub_refs.append(ps_match)
                        result.edges.append(
                            EdgeRecord(
                                source=name,
                                relation="references_pubsub",
                                target=ps_match,
                                source_path=path,
                                line=_find_line(content, ps_match),
                                confidence="parsed",
                                detail=ekey,
                            )
                        )
                    if _PUBSUB_ENV_NAME_RE.search(ekey) and eval_raw.strip() and not _PUBSUB_PATH_RE.search(eval_raw):
                        pubsub_refs.append(eval_raw.strip())
                        result.edges.append(
                            EdgeRecord(
                                source=name,
                                relation="references_pubsub",
                                target=eval_raw.strip(),
                                source_path=path,
                                line=_find_line(content, ekey),
                                confidence="parsed",
                                detail=ekey,
                            )
                        )

        for vol in pod_spec.get("volumes") or []:
            if not isinstance(vol, dict):
                continue
            cm = (vol.get("configMap") or {}).get("name")
            if cm:
                configmaps.append(str(cm))
                result.edges.append(
                    EdgeRecord(
                        source=name,
                        relation="uses_configmap",
                        target=str(cm),
                        source_path=path,
                        line=line,
                        confidence="parsed",
                    )
                )

        attrs.update(
            {
                "images": sorted(set(images)),
                "configmaps": sorted(set(configmaps)),
                "secret_refs": sorted(set(secret_refs)),
                "pubsub_refs": sorted(set(pubsub_refs)),
                "commands": commands,
            }
        )

    elif k == "Service":
        spec = obj.get("spec") or {}
        if isinstance(spec, dict):
            attrs["service_type"] = spec.get("type", "ClusterIP")
            attrs["selector"] = spec.get("selector") or {}
            attrs["ports"] = [
                {"port": p.get("port"), "targetPort": p.get("targetPort"), "protocol": p.get("protocol", "TCP")}
                for p in (spec.get("ports") or [])
                if isinstance(p, dict)
            ]

    elif k == "Ingress":
        spec = obj.get("spec") or {}
        backends: list[str] = []
        for rule in (spec.get("rules") or []) if isinstance(spec, dict) else []:
            http = (rule.get("http") or {}) if isinstance(rule, dict) else {}
            for p_entry in http.get("paths") or []:
                backend = (p_entry.get("backend") or {}) if isinstance(p_entry, dict) else {}
                svc = (backend.get("service") or {}).get("name") or backend.get("serviceName")
                if svc:
                    backends.append(str(svc))
                    result.edges.append(
                        EdgeRecord(
                            source=name,
                            relation="routes_to",
                            target=str(svc),
                            source_path=path,
                            line=line,
                            confidence="parsed",
                        )
                    )
        attrs["backends"] = sorted(set(backends))

    elif k == "HorizontalPodAutoscaler":
        spec = obj.get("spec") or {}
        ref = (spec.get("scaleTargetRef") or {}) if isinstance(spec, dict) else {}
        target_name = ref.get("name")
        if target_name:
            attrs["scale_target"] = f"{ref.get('kind', '')}/{target_name}"
            attrs["min_replicas"] = spec.get("minReplicas")
            attrs["max_replicas"] = spec.get("maxReplicas")
            result.edges.append(
                EdgeRecord(
                    source=name,
                    relation="scales",
                    target=str(target_name),
                    source_path=path,
                    line=line,
                    confidence="parsed",
                )
            )

    elif k == "ConfigMap":
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        attrs["keys"] = sorted(str(dk) for dk in data.keys())
        for dk, dv in data.items():
            if not isinstance(dv, str) or _SENSITIVE_KEY_RE.search(str(dk)):
                continue
            for ps_match in _PUBSUB_PATH_RE.findall(dv):
                result.edges.append(
                    EdgeRecord(
                        source=name,
                        relation="references_pubsub",
                        target=ps_match,
                        source_path=path,
                        line=_find_line(content, ps_match),
                        confidence="parsed",
                        detail=str(dk),
                    )
                )

    elif k == "Secret":
        # Safety: store metadata and key names only, NEVER secret values.
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        sdata = obj.get("stringData") if isinstance(obj.get("stringData"), dict) else {}
        attrs["secret_type"] = obj.get("type", "Opaque")
        attrs["keys"] = sorted(set(str(x) for x in data.keys()) | set(str(x) for x in sdata.keys()))

    result.inventory_items.append(
        InventoryItemRecord(
            platform="gke",
            item_type=k,
            name=name,
            namespace_or_schema=namespace,
            source_path=path,
            start_line=line,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )


def _parse_helm_values(doc: dict[str, Any], content: str, path: str, result: ExtractionResult) -> bool:
    fname = Path(path).name.lower()
    is_values_file = fname.startswith("values") and fname.endswith((".yaml", ".yml"))
    has_helm_shape = isinstance(doc.get("image"), dict) and ("repository" in doc["image"] or "tag" in doc["image"])
    if not (is_values_file or has_helm_shape):
        return False

    release_name = str(doc.get("fullnameOverride") or doc.get("nameOverride") or Path(path).parent.name or Path(path).stem)
    attrs: dict[str, Any] = {}
    images: list[str] = []

    def _collect_images(node: Any, prefix: str = "") -> None:
        if isinstance(node, dict):
            if "repository" in node and isinstance(node["repository"], str):
                repo = node["repository"]
                tag = node.get("tag")
                img = f"{repo}:{tag}" if tag else repo
                images.append(img)
            for k_sub, v_sub in node.items():
                if not _SENSITIVE_KEY_RE.search(str(k_sub)):
                    _collect_images(v_sub, f"{prefix}.{k_sub}" if prefix else str(k_sub))
        elif isinstance(node, list):
            for item in node:
                _collect_images(item, prefix)

    _collect_images(doc)
    if "replicaCount" in doc:
        attrs["replica_count"] = doc["replicaCount"]
    if isinstance(doc.get("service"), dict):
        attrs["service"] = doc["service"]
    attrs["images"] = sorted(set(images))

    for img in attrs["images"]:
        line = _find_line(content, img.split(":")[0])
        result.entities.append(
            EntityRecord(name=img, kind="container_image", source_path=path, start_line=line, end_line=line)
        )
        result.edges.append(
            EdgeRecord(
                source=release_name,
                relation="uses_image",
                target=img,
                source_path=path,
                line=line,
                confidence="parsed",
            )
        )

    for ps in set(_PUBSUB_PATH_RE.findall(content)):
        result.edges.append(
            EdgeRecord(
                source=release_name,
                relation="references_pubsub",
                target=ps,
                source_path=path,
                line=_find_line(content, ps),
                confidence="parsed",
            )
        )

    result.entities.append(
        EntityRecord(
            name=release_name,
            kind="helm_values",
            source_path=path,
            start_line=1,
            end_line=1,
            signature=f"HelmValues/{release_name}",
        )
    )
    result.inventory_items.append(
        InventoryItemRecord(
            platform="gke",
            item_type="HelmValues",
            name=release_name,
            namespace_or_schema=str(doc.get("namespace", "")),
            source_path=path,
            start_line=1,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )
    return True


def import_gke(content: str, kind: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    if kind not in ("yaml", "json"):
        return result

    docs = _load_structured_docs(content, kind)
    if not docs:
        return result

    k8s_objs = _expand_k8s_objects(docs)
    if k8s_objs:
        for obj in k8s_objs:
            _parse_k8s_object(obj, content, path, result)
        return result.deduplicate()

    # Check for Helm values file if not a Kubernetes manifest
    if kind == "yaml" and len(docs) == 1 and isinstance(docs[0], dict):
        _parse_helm_values(docs[0], content, path, result)

    return result.deduplicate()
