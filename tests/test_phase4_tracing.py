import json
from pathlib import Path

from app.agent.tools import run_tool
from app.cli import main as cli_main
from app.config import settings
from app.db import init_db
from app.indexer import index_all_roots
from app.main import process_map, trace


def _create_full_stack_workspace(tmp_path: Path, monkeypatch) -> Path:
    ws = tmp_path / "full_stack"
    (ws / "src").mkdir(parents=True)
    (ws / "gke").mkdir(parents=True)
    (ws / "vm").mkdir(parents=True)
    (ws / "pubsub").mkdir(parents=True)
    (ws / "oracle").mkdir(parents=True)

    # C binary #1: GKE rating worker (uses inline OCI SQL + publishes to Pub/Sub topic)
    (ws / "src" / "rating_worker.c").write_text(
        """#include <stdio.h>

static int publish_event(const char *topic, long inv_id) {
    return inv_id > 0;
}

int rate_usage(long inv_id) {
    const char *sql = "UPDATE BILLING.INVOICE SET AMOUNT = AMOUNT + 10 WHERE INVOICE_ID = :1";
    (void)sql;
    return publish_event("projects/demo-prod/topics/billing-invoice-events", inv_id);
}

int main(void) {
    return rate_usage(42);
}
""",
        encoding="utf-8",
    )

    # C / Pro*C binary #2: VM nightly AR reconciliation (also has main() -> tests no main() collision!)
    (ws / "src" / "ar_reconcile.pc").write_text(
        """int post_ar_ledger(long inv_id) {
    EXEC SQL SELECT INVOICE_ID FROM INVOICE_SYN WHERE INVOICE_ID = :inv_id;
    EXEC SQL CALL BILLING.PKG_AR_POSTING.POST_INVOICE(:inv_id);
    return 0;
}

int main(void) {
    return post_ar_ledger(99);
}
""",
        encoding="utf-8",
    )

    # GKE Service + Deployment running rating_worker
    (ws / "gke" / "rating.yaml").write_text(
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: billing-rating-svc
  namespace: billing-prod
spec:
  replicas: 3
  template:
    metadata:
      labels:
        app: billing-rating
    spec:
      containers:
        - name: rating
          image: us-central1-docker.pkg.dev/demo/billing/rating-worker:v2.5.0
          command: ["/opt/billing/bin/rating_worker"]
---
apiVersion: v1
kind: Service
metadata:
  name: billing-rating-api
  namespace: billing-prod
spec:
  selector:
    app: billing-rating
  ports:
    - port: 8080
""",
        encoding="utf-8",
    )

    # VM systemd timer + service running ar_reconcile
    (ws / "vm" / "ar-reconcile.service").write_text(
        """[Unit]
Description=Nightly AR Reconciliation

[Service]
ExecStart=/opt/ensemble/bin/ar_reconcile --daily
""",
        encoding="utf-8",
    )
    (ws / "vm" / "ar-reconcile.timer").write_text(
        """[Unit]
Description=Nightly AR Timer

[Timer]
OnCalendar=*-*-* 02:30:00
""",
        encoding="utf-8",
    )

    # Pub/Sub topic + subscription + DLQ
    (ws / "pubsub" / "messaging.yaml").write_text(
        """topics:
  - name: projects/demo-prod/topics/billing-invoice-events
  - name: projects/demo-prod/topics/billing-invoice-dlq
subscriptions:
  - name: projects/demo-prod/subscriptions/ar-invoice-sub
    topic: projects/demo-prod/topics/billing-invoice-events
    deadLetterPolicy:
      deadLetterTopic: projects/demo-prod/topics/billing-invoice-dlq
      maxDeliveryAttempts: 5
    pushConfig:
      pushEndpoint: https://ar-consumer.internal/events
""",
        encoding="utf-8",
    )

    # Oracle DDL, Synonym, PL/SQL package, and Explain Plan
    (ws / "oracle" / "billing.sql").write_text(
        """CREATE TABLE BILLING.INVOICE (
    INVOICE_ID NUMBER PRIMARY KEY,
    AMOUNT NUMBER(12,2)
);

CREATE OR REPLACE PUBLIC SYNONYM INVOICE_SYN FOR BILLING.INVOICE;

CREATE OR REPLACE PACKAGE BODY BILLING.PKG_AR_POSTING AS
  PROCEDURE POST_INVOICE(p_inv_id IN NUMBER) IS
  BEGIN
    UPDATE BILLING.INVOICE SET AMOUNT = AMOUNT WHERE INVOICE_ID = p_inv_id;
  END;
END PKG_AR_POSTING;
/
""",
        encoding="utf-8",
    )

    (ws / "oracle" / "invoice_fts.plan").write_text(
        """Plan hash value: 777123456
----------------------------------------------------------------------------------
| Id  | Operation          | Name    | Rows  | Bytes | Cost (%CPU)| Time     |
----------------------------------------------------------------------------------
|   0 | SELECT STATEMENT   |         |  5000 |  200K |   950   (3)| 00:00:02 |
|   1 |  TABLE ACCESS FULL | INVOICE |  5000 |  200K |   950   (3)| 00:00:02 |
----------------------------------------------------------------------------------
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "workspace_roots", str(ws))
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "phase4.sqlite3"))
    init_db()
    return ws


def test_unified_cross_layer_transaction_tracing_and_process_map(tmp_path, monkeypatch, capsys):
    _create_full_stack_workspace(tmp_path, monkeypatch)

    summary = index_all_roots()
    assert summary["indexed"] == 8
    assert summary["resolution"]["platform_links_resolved"] >= 8

    # 1. Downstream trace from GKE Service spans GKE -> C Code -> Pub/Sub -> Oracle, with NO main() bleed!
    tr = trace(start="billing-rating-api", direction="downstream", max_hops=6, limit=150)
    layers = tr["layers"]
    assert set(layers.keys()) >= {"gke", "code", "pubsub", "oracle"}

    code_names = {n["name"] for n in layers["code"]}
    assert "rate_usage" in code_names
    assert "post_ar_ledger" not in code_names  # scoped main() prevents cross-binary bleed!

    pubsub_names = {n["name"] for n in layers["pubsub"]}
    assert any("billing-invoice-events" in n for n in pubsub_names)
    assert any("ar-invoice-sub" in n for n in pubsub_names)

    oracle_names = {n["name"] for n in layers["oracle"]}
    assert any("INVOICE" in n for n in oracle_names)

    # Every step carries path:line [confidence] evidence
    assert len(tr["steps"]) >= 6
    assert all("[" in s["evidence"] and "]" in s["evidence"] for s in tr["steps"])
    assert tr["confidence_summary"].get("resolved", 0) >= 5

    # 2. Upstream trace from BILLING.INVOICE reaches BOTH GKE/C rating AND VM/Pro*C/PLSQL AR paths
    up = trace(start="BILLING.INVOICE", direction="upstream", max_hops=5, limit=150)
    up_sources = {s["from"] for s in up["steps"]}
    assert "rate_usage" in up_sources
    assert "BILLING.PKG_AR_POSTING.POST_INVOICE" in up_sources
    assert "ar-reconcile.timer" in up_sources or "ar-reconcile.service" in up_sources

    # 3. Business process map includes flows, messaging topology, Oracle FTS alerts, and Mermaid flowchart
    pm = process_map(q="", limit=50)
    assert pm["flow_count"] >= 2
    assert any(f["entry"] == "billing-rating-svc" for f in pm["flows"])
    assert len(pm["messaging_topology"]) == 1
    assert pm["messaging_topology"][0]["dead_letter_topic"].endswith("billing-invoice-dlq")
    assert len(pm["oracle_plan_alerts"]) == 1
    assert "INVOICE" in pm["oracle_plan_alerts"][0]["full_table_scans"]
    assert pm["mermaid"].startswith("flowchart LR")

    # 4. Agent tools & CLI subcommands work cleanly
    tool_tr = run_tool("trace_transaction", {"start": "ar-reconcile.timer", "direction": "downstream", "max_hops": 5})
    assert any(s["to"] == "BILLING.PKG_AR_POSTING.POST_INVOICE" for s in tool_tr["steps"])

    tool_pm = run_tool("get_business_process_map", {"query": "rating"})
    assert tool_pm["flow_count"] >= 1

    assert cli_main(["trace", "billing-rating-svc", "--direction", "downstream", "--hops", "5"]) == 0
    cli_tr = json.loads(capsys.readouterr().out)
    assert any(s["relation"] == "runs_module" for s in cli_tr["steps"])

    assert cli_main(["process-map", "invoice"]) == 0
    cli_pm = json.loads(capsys.readouterr().out)
    assert "flowchart LR" in cli_pm["mermaid"]
