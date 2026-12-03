"""Offline Google Cloud Pub/Sub topic, subscription, DLQ, retry, and IAM importer."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from app.analysis.models import EdgeRecord, EntityRecord, ExtractionResult, InventoryItemRecord

_TOPIC_RE = re.compile(r"^projects/(?P<project>[^/]+)/topics/(?P<name>[\w.-]+)$")
_SUB_RE = re.compile(r"^projects/(?P<project>[^/]+)/subscriptions/(?P<name>[\w.-]+)$")


def _find_line(content: str, needle: str) -> int:
    if not needle:
        return 1
    for idx, line in enumerate(content.splitlines(), start=1):
        if needle in line:
            return idx
    return 1


def _short_name(full_or_short: str) -> str:
    return full_or_short.rsplit("/", 1)[-1] if "/" in full_or_short else full_or_short


def _project_from_resource(res: str) -> str:
    parts = res.split("/")
    if len(parts) >= 2 and parts[0] == "projects":
        return parts[1]
    return ""


def _record_topic(obj: dict[str, Any], content: str, path: str, result: ExtractionResult) -> None:
    full_name = str(obj.get("name") or obj.get("topic") or "").strip()
    if not full_name:
        return
    short = _short_name(full_name)
    project = _project_from_resource(full_name)
    line = _find_line(content, full_name)

    attrs: dict[str, Any] = {
        "full_name": full_name,
        "labels": obj.get("labels") if isinstance(obj.get("labels"), dict) else {},
        "message_retention_duration": obj.get("messageRetentionDuration", ""),
        "kms_key_name": obj.get("kmsKeyName", ""),
        "schema_settings": obj.get("schemaSettings") if isinstance(obj.get("schemaSettings"), dict) else {},
    }

    result.entities.append(
        EntityRecord(
            name=full_name,
            kind="pubsub_topic",
            source_path=path,
            start_line=line,
            end_line=line,
            signature=f"PubSubTopic/{short}",
            detail=json.dumps({"short_name": short, "project": project}),
        )
    )
    result.inventory_items.append(
        InventoryItemRecord(
            platform="pubsub",
            item_type="pubsub_topic",
            name=short,
            namespace_or_schema=project,
            source_path=path,
            start_line=line,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )

    if isinstance(obj.get("iamPolicy"), dict):
        _record_iam_policy(obj["iamPolicy"], full_name, content, path, result)
    elif isinstance(obj.get("bindings"), list):
        _record_iam_policy(obj, full_name, content, path, result)


def _record_subscription(obj: dict[str, Any], content: str, path: str, result: ExtractionResult) -> None:
    full_name = str(obj.get("name") or obj.get("subscription") or "").strip()
    topic = str(obj.get("topic") or "").strip()
    if not full_name:
        return

    short = _short_name(full_name)
    project = _project_from_resource(full_name) or _project_from_resource(topic)
    line = _find_line(content, full_name)

    dlq = obj.get("deadLetterPolicy") if isinstance(obj.get("deadLetterPolicy"), dict) else {}
    retry = obj.get("retryPolicy") if isinstance(obj.get("retryPolicy"), dict) else {}
    push = obj.get("pushConfig") if isinstance(obj.get("pushConfig"), dict) else {}
    dlq_topic = str(dlq.get("deadLetterTopic", "")).strip()
    push_endpoint = str(push.get("pushEndpoint", "")).strip()

    attrs: dict[str, Any] = {
        "full_name": full_name,
        "topic": topic,
        "ack_deadline_seconds": obj.get("ackDeadlineSeconds"),
        "message_retention_duration": obj.get("messageRetentionDuration", ""),
        "retain_acked_messages": obj.get("retainAckedMessages", False),
        "enable_message_ordering": obj.get("enableMessageOrdering", False),
        "filter": obj.get("filter", ""),
        "dead_letter_topic": dlq_topic,
        "max_delivery_attempts": dlq.get("maxDeliveryAttempts"),
        "retry_min_backoff": retry.get("minimumBackoff", ""),
        "retry_max_backoff": retry.get("maximumBackoff", ""),
        "push_endpoint": push_endpoint,
        "labels": obj.get("labels") if isinstance(obj.get("labels"), dict) else {},
    }

    result.entities.append(
        EntityRecord(
            name=full_name,
            kind="pubsub_subscription",
            source_path=path,
            start_line=line,
            end_line=line,
            signature=f"PubSubSubscription/{short}",
            detail=json.dumps({"short_name": short, "project": project, "topic": topic}),
        )
    )

    if topic:
        result.edges.append(
            EdgeRecord(
                source=full_name,
                relation="subscribes_to",
                target=topic,
                source_path=path,
                line=_find_line(content, topic),
                confidence="parsed",
            )
        )

    if dlq_topic:
        result.edges.append(
            EdgeRecord(
                source=full_name,
                relation="dead_letters_to",
                target=dlq_topic,
                source_path=path,
                line=_find_line(content, dlq_topic),
                confidence="parsed",
                detail=f"maxDeliveryAttempts={dlq.get('maxDeliveryAttempts', '')}",
            )
        )

    if push_endpoint:
        result.edges.append(
            EdgeRecord(
                source=full_name,
                relation="pushes_to",
                target=push_endpoint,
                source_path=path,
                line=_find_line(content, push_endpoint),
                confidence="parsed",
            )
        )

    result.inventory_items.append(
        InventoryItemRecord(
            platform="pubsub",
            item_type="pubsub_subscription",
            name=short,
            namespace_or_schema=project,
            source_path=path,
            start_line=line,
            attributes=json.dumps(attrs, sort_keys=True),
        )
    )

    if isinstance(obj.get("iamPolicy"), dict):
        _record_iam_policy(obj["iamPolicy"], full_name, content, path, result)
    elif isinstance(obj.get("bindings"), list):
        _record_iam_policy(obj, full_name, content, path, result)


def _record_iam_policy(
    policy: dict[str, Any],
    resource_name: str,
    content: str,
    path: str,
    result: ExtractionResult,
) -> None:
    bindings = policy.get("bindings")
    if not isinstance(bindings, list):
        return
    clean_bindings: list[dict[str, Any]] = []
    for b in bindings:
        if not isinstance(b, dict):
            continue
        role = str(b.get("role", "")).strip()
        members = [str(m).strip() for m in (b.get("members") or []) if str(m).strip()]
        if not role or not members:
            continue
        clean_bindings.append({"role": role, "members": members})
        line = _find_line(content, role)
        for member in members:
            result.edges.append(
                EdgeRecord(
                    source=member,
                    relation="has_iam_role",
                    target=resource_name,
                    source_path=path,
                    line=line,
                    confidence="parsed",
                    detail=role,
                )
            )

    if clean_bindings:
        result.inventory_items.append(
            InventoryItemRecord(
                platform="pubsub",
                item_type="pubsub_iam_policy",
                name=_short_name(resource_name),
                namespace_or_schema=_project_from_resource(resource_name),
                source_path=path,
                start_line=1,
                attributes=json.dumps({"resource": resource_name, "bindings": clean_bindings}, sort_keys=True),
            )
        )


def _classify_and_record(obj: dict[str, Any], content: str, path: str, result: ExtractionResult) -> None:
    name = str(obj.get("name", "")).strip()
    if _SUB_RE.match(name) or ("topic" in obj and ("ackDeadlineSeconds" in obj or "deadLetterPolicy" in obj or "pushConfig" in obj or "retryPolicy" in obj or "subscription" in obj)):
        _record_subscription(obj, content, path, result)
        return
    if _TOPIC_RE.match(name):
        _record_topic(obj, content, path, result)
        return

    # Bundled export format: {"topics": [...], "subscriptions": [...], "iam": {...}}
    handled = False
    if isinstance(obj.get("topics"), list):
        for t in obj["topics"]:
            if isinstance(t, dict):
                _record_topic(t, content, path, result)
                handled = True
            elif isinstance(t, str):
                _record_topic({"name": t}, content, path, result)
                handled = True
    if isinstance(obj.get("subscriptions"), list):
        for s in obj["subscriptions"]:
            if isinstance(s, dict):
                _record_subscription(s, content, path, result)
                handled = True

    if isinstance(obj.get("bindings"), list) and not handled:
        # Standalone `gcloud pubsub ... get-iam-policy` export
        res = str(obj.get("resource") or Path(path).stem)
        is_pubsub_iam = any(
            isinstance(b, dict) and "pubsub" in str(b.get("role", "")).lower()
            for b in obj["bindings"]
        )
        if is_pubsub_iam or "pubsub" in path.lower():
            _record_iam_policy(obj, res, content, path, result)


def import_pubsub(content: str, kind: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    if kind not in ("yaml", "json"):
        return result

    try:
        if kind == "json":
            docs = [json.loads(content)]
        else:
            docs = [d for d in yaml.safe_load_all(content) if d is not None]
    except (yaml.YAMLError, json.JSONDecodeError):
        return result

    for doc in docs:
        if isinstance(doc, list):
            for entry in doc:
                if isinstance(entry, dict):
                    _classify_and_record(entry, content, path, result)
        elif isinstance(doc, dict):
            _classify_and_record(doc, content, path, result)

    return result.deduplicate()
