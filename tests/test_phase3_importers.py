import json
from pathlib import Path

from app.agent.tools import run_tool
from app.cli import main as cli_main
from app.config import settings
from app.db import init_db
from app.indexer import index_all_roots
from app.main import graph, inventory, stats


def _create_synthetic_platform_workspace(tmp_path: Path, monkeypatch) -> Path:
    ws = tmp_path / "platform_exports"
    (ws / "gke").mkdir(parents=True)
    (ws / "vm").mkdir(parents=True)
    (ws / "pubsub").mkdir(parents=True)
    (ws / "oracle").mkdir(parents=True)

    # 1. GKE manifests (multi-doc + List + Secret redaction check) + Helm values
    (ws / "gke" / "billing_export.yaml").write_text(
        """apiVersion: v1
kind: List
items:
  - apiVersion: apps/v1
    kind: Deployment
    metadata:
      name: billing-rating-svc
      namespace: billing-prod
    spec:
      replicas: 4
      template:
        metadata:
          labels:
            app: billing-rating
            tier: core
        spec:
          serviceAccountName: billing-gsa
          containers:
            - name: rating
              image: us-central1-docker.pkg.dev/demo/billing/rating:v2.4.1
              command: ["/opt/billing/bin/rating_worker"]
              envFrom:
                - configMapRef:
                    name: billing-config
                - secretRef:
                    name: oracle-wallet-secret
              env:
                - name: PUBSUB_INVOICE_TOPIC
                  value: projects/demo-prod/topics/billing-invoice-events
                - name: DB_PASSWORD
                  value: super-secret-do-not-store
  - apiVersion: v1
    kind: Service
    metadata:
      name: billing-rating-api
      namespace: billing-prod
    spec:
      selector:
        app: billing-rating
      ports:
        - port: 8080
          targetPort: 8080
  - apiVersion: v1
    kind: Secret
    metadata:
      name: oracle-wallet-secret
      namespace: billing-prod
    type: Opaque
    stringData:
      wallet_pass: top-secret-value-never-index
  - apiVersion: batch/v1
    kind: CronJob
    metadata:
      name: ar-aging-nightly
      namespace: billing-prod
    spec:
      schedule: "0 3 * * *"
      jobTemplate:
        spec:
          template:
            spec:
              containers:
                - name: aging
                  image: us-central1-docker.pkg.dev/demo/billing/ar-aging:v1.9.0
---
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: billing-rating-hpa
  namespace: billing-prod
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: billing-rating-svc
  minReplicas: 2
  maxReplicas: 12
""",
        encoding="utf-8",
    )

    (ws / "gke" / "values-prod.yaml").write_text(
        """fullnameOverride: ar-ledger-consumer
replicaCount: 3
image:
  repository: us-central1-docker.pkg.dev/demo/billing/ar-consumer
  tag: "3.1.0"
pubsub:
  subscription: projects/demo-prod/subscriptions/ar-invoice-sub
""",
        encoding="utf-8",
    )

    # 2. Compute Engine VM inventory, systemd service + timer, and crontab
    (ws / "vm" / "gce_instances.json").write_text(
        json.dumps(
            [
                {
                    "name": "ensemble-batch-vm-01",
                    "zone": "https://www.googleapis.com/compute/v1/projects/demo/zones/us-central1-a",
                    "machineType": "https://www.googleapis.com/compute/v1/projects/demo/zones/us-central1-a/machineTypes/n2-standard-8",
                    "status": "RUNNING",
                    "labels": {"env": "prod", "domain": "billing"},
                    "tags": {"items": ["billing-batch", "oracle-client"]},
                    "serviceAccounts": [{"email": "batch-sa@demo-prod.iam.gserviceaccount.com"}],
                    "metadata": {
                        "items": [
                            {"key": "startup-script-url", "value": "gs://demo-scripts/init.sh"},
                            {"key": "ssh-keys", "value": "DO-NOT-STORE"},
                        ]
                    },
                }
            ],
            indent=2,
        ),
        encoding="utf-8",
    )

    (ws / "vm" / "ar-reconcile.service").write_text(
        """[Unit]
Description=Ensemble AR Reconciliation Daemon
After=network.target oracle-client.service

[Service]
User=billing
WorkingDirectory=/opt/ensemble/ar
EnvironmentFile=-/etc/ensemble/ar.env
Environment="TNS_ADMIN=/opt/oracle/network"
ExecStart=/opt/ensemble/bin/ar_reconcile --mode=daily
Restart=on-failure
""",
        encoding="utf-8",
    )

    (ws / "vm" / "ar-reconcile.timer").write_text(
        """[Unit]
Description=Nightly AR Reconciliation Timer

[Timer]
OnCalendar=*-*-* 02:30:00
Persistent=true
""",
        encoding="utf-8",
    )

    (ws / "vm" / "billing.crontab").write_text(
        "# Nightly invoice extract\n"
        "15 1 * * * /opt/ensemble/bin/extract_invoices --cycle=all\n",
        encoding="utf-8",
    )

    # 3. Pub/Sub topics, subscriptions (with DLQ, retry, push, IAM)
    (ws / "pubsub" / "topics.json").write_text(
        json.dumps(
            [
                {
                    "name": "projects/demo-prod/topics/billing-invoice-events",
                    "messageRetentionDuration": "604800s",
                    "labels": {"domain": "billing"},
                },
                {
                    "name": "projects/demo-prod/topics/billing-invoice-dlq",
                    "labels": {"role": "dlq"},
                },
            ],
            indent=2,
        ),
        encoding="utf-8",
    )

    (ws / "pubsub" / "subscriptions.yaml").write_text(
        """- name: projects/demo-prod/subscriptions/ar-invoice-sub
  topic: projects/demo-prod/topics/billing-invoice-events
  ackDeadlineSeconds: 60
  deadLetterPolicy:
    deadLetterTopic: projects/demo-prod/topics/billing-invoice-dlq
    maxDeliveryAttempts: 5
  retryPolicy:
    minimumBackoff: 10s
    maximumBackoff: 600s
  pushConfig:
    pushEndpoint: https://ar-consumer.internal/events
  iamPolicy:
    bindings:
      - role: roles/pubsub.subscriber
        members:
          - serviceAccount:billing-gsa@demo-prod.iam.gserviceaccount.com
""",
        encoding="utf-8",
    )

    # 4. Oracle Exadata DDL, PL/SQL package spec+body, and sanitized DBMS_XPLAN
    (ws / "oracle" / "schema.ddl").write_text(
        """CREATE TABLE BILLING.CUSTOMER (
    CUSTOMER_ID NUMBER PRIMARY KEY,
    STATUS VARCHAR2(20)
);

CREATE TABLE BILLING.INVOICE (
    INVOICE_ID NUMBER PRIMARY KEY,
    CUSTOMER_ID NUMBER REFERENCES BILLING.CUSTOMER(CUSTOMER_ID),
    AMOUNT NUMBER(12,2)
);

CREATE INDEX BILLING.IDX_INV_CUST ON BILLING.INVOICE(CUSTOMER_ID);

CREATE OR REPLACE VIEW BILLING.V_OPEN_INVOICES AS
SELECT i.INVOICE_ID, c.CUSTOMER_ID
FROM BILLING.INVOICE i
JOIN BILLING.CUSTOMER c ON i.CUSTOMER_ID = c.CUSTOMER_ID;

CREATE OR REPLACE PUBLIC SYNONYM INVOICE_SYN FOR BILLING.INVOICE;
""",
        encoding="utf-8",
    )

    (ws / "oracle" / "pkg_ar_posting.pkb").write_text(
        """CREATE OR REPLACE PACKAGE BODY BILLING.PKG_AR_POSTING AS
  PROCEDURE POST_INVOICE(p_inv_id IN NUMBER) IS
  BEGIN
    UPDATE BILLING.INVOICE SET AMOUNT = AMOUNT WHERE INVOICE_ID = p_inv_id;
    BILLING.PKG_AUDIT.LOG_EVENT(p_inv_id);
  END;

  FUNCTION GET_OPEN_COUNT(p_cust_id IN NUMBER) RETURN NUMBER IS
    v_cnt NUMBER;
  BEGIN
    SELECT COUNT(*) INTO v_cnt FROM BILLING.INVOICE WHERE CUSTOMER_ID = p_cust_id;
    RETURN v_cnt;
  END;
END PKG_AR_POSTING;
/
""",
        encoding="utf-8",
    )

    (ws / "oracle" / "invoice_aging.plan").write_text(
        """Plan hash value: 3918274651

-------------------------------------------------------------------------------------
| Id  | Operation          | Name         | Rows  | Bytes | Cost (%CPU)| Time     |
-------------------------------------------------------------------------------------
|   0 | SELECT STATEMENT   |              |  1200 | 48000 |   412   (2)| 00:00:01 |
|   1 |  HASH JOIN         |              |  1200 | 48000 |   412   (2)| 00:00:01 |
|   2 |   TABLE ACCESS FULL| INVOICE      | 50000 |  1200K|   380   (1)| 00:00:01 |
|   3 |   INDEX RANGE SCAN | IDX_INV_CUST |  1200 | 14400 |    30   (0)| 00:00:01 |
-------------------------------------------------------------------------------------
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "workspace_roots", str(ws))
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "phase3.sqlite3"))
    init_db()
    return ws


def test_phase3_importers_and_cross_inventory_resolution(tmp_path, monkeypatch, capsys):
    _create_synthetic_platform_workspace(tmp_path, monkeypatch)

    summary = index_all_roots()
    assert summary["indexed"] == 11
    assert summary["inventory_items_indexed"] >= 16
    assert summary["resolution"]["platform_links_resolved"] >= 8

    # Check stats breakdown across all 4 platforms
    st = stats()
    assert set(st["inventory_by_platform"].keys()) == {"gke", "vm", "pubsub", "oracle"}

    # 1. GKE checks: Deployment, Secret value redaction, HelmValues, Service->Deployment resolved edge
    gke_items = inventory(platform="gke", item_type=None, q="", limit=50)["items"]
    secret_item = next(i for i in gke_items if i["item_type"] == "Secret")
    assert secret_item["attributes"]["keys"] == ["wallet_pass"]
    assert "top-secret-value-never-index" not in json.dumps(secret_item)

    dep_item = next(i for i in gke_items if i["name"] == "billing-rating-svc")
    assert "super-secret-do-not-store" not in json.dumps(dep_item)
    assert "projects/demo-prod/topics/billing-invoice-events" in dep_item["attributes"]["pubsub_refs"]

    helm_item = next(i for i in gke_items if i["item_type"] == "HelmValues")
    assert helm_item["name"] == "ar-ledger-consumer"
    assert "us-central1-docker.pkg.dev/demo/billing/ar-consumer:3.1.0" in helm_item["attributes"]["images"]

    svc_edges = graph(limit=100, confidence="resolved", relation="selects_workload")["edges"]
    assert any(e["source"] == "billing-rating-api" and e["target"] == "billing-rating-svc" for e in svc_edges)

    # 2. VM checks: GCE instance (ssh-keys redacted), systemd timer -> service resolved, crontab
    vm_items = inventory(platform="vm", item_type=None, q="", limit=50)["items"]
    gce = next(i for i in vm_items if i["item_type"] == "vm_instance")
    assert gce["name"] == "ensemble-batch-vm-01"
    assert "ssh-keys" not in gce["attributes"]["metadata_keys"]
    assert any(i["item_type"] == "batch_job" and i["attributes"]["binary"] == "extract_invoices" for i in vm_items)

    timer_edges = graph(limit=100, confidence="resolved", relation="triggers")["edges"]
    assert any(
        e["source"] == "ar-reconcile.timer"
        and e["target"] == "ar-reconcile.service"
        and e["target_path"].endswith("ar-reconcile.service")
        for e in timer_edges
    )

    # 3. Pub/Sub checks: DLQ, retry, push endpoint, IAM, resolved subscribes_to/dead_letters_to
    ps_items = inventory(platform="pubsub", item_type="pubsub_subscription", q="ar-invoice", limit=20)["items"]
    assert len(ps_items) == 1
    sub_attrs = ps_items[0]["attributes"]
    assert sub_attrs["dead_letter_topic"].endswith("billing-invoice-dlq")
    assert sub_attrs["max_delivery_attempts"] == 5
    assert sub_attrs["retry_min_backoff"] == "10s"

    dlq_edges = graph(limit=100, confidence="resolved", relation="dead_letters_to")["edges"]
    assert any(e["target"].endswith("billing-invoice-dlq") and e["target_path"].endswith("topics.json") for e in dlq_edges)

    iam_edges = graph(limit=100, confidence=None, relation="has_iam_role")["edges"]
    assert any("billing-gsa" in e["source"] and e["detail"] == "roles/pubsub.subscriber" for e in iam_edges)

    # 4. Oracle checks: DDL, PL/SQL package body routines & table writes/reads, synonym, DBMS_XPLAN FTS
    oracle_items = inventory(platform="oracle", item_type=None, q="", limit=50)["items"]
    pkg = next(i for i in oracle_items if i["item_type"] == "oracle_package_body")
    assert set(pkg["attributes"]["routines"]) == {"GET_OPEN_COUNT", "POST_INVOICE"}

    xplan = next(i for i in oracle_items if i["item_type"] == "explain_plan")
    assert xplan["attributes"]["plan_hash_value"] == "3918274651"
    assert xplan["attributes"]["max_cost"] == 412
    assert "INVOICE" in xplan["attributes"]["full_table_scans"]

    syn_edges = graph(limit=100, confidence="resolved", relation="aliases")["edges"]
    assert any(e["source"] == "INVOICE_SYN" and e["target"] == "BILLING.INVOICE" for e in syn_edges)

    write_edges = graph(limit=100, confidence="resolved", relation="writes_table")["edges"]
    assert any(e["source"] == "BILLING.PKG_AR_POSTING.POST_INVOICE" and e["target"] == "BILLING.INVOICE" for e in write_edges)

    # 5. Agent tool & CLI inventory checks
    tool_res = run_tool("query_platform_inventory", {"platform": "oracle", "item_type": "explain_plan"})
    assert len(tool_res["items"]) == 1

    assert cli_main(["inventory", "--platform", "pubsub", "--type", "pubsub_topic"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert len(cli_out["items"]) == 2
