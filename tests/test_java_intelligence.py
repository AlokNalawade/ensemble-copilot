import json
from pathlib import Path

from app.config import settings
from app.db import init_db
from app.indexer import index_all_roots
from app.main import call_graph, graph, inventory, trace


def test_java_ast_spring_jpa_pubsub_jni_and_tracing(tmp_path: Path, monkeypatch):
    ws = tmp_path / "java_billing_stack"
    java_pkg = ws / "billing-api" / "src" / "main" / "java" / "com" / "ensemble" / "billing"
    res_dir = ws / "billing-api" / "src" / "main" / "resources"
    c_dir = ws / "native"
    gke_dir = ws / "gke"
    oracle_dir = ws / "oracle"
    pubsub_dir = ws / "pubsub"
    for d in (java_pkg, res_dir, c_dir, gke_dir, oracle_dir, pubsub_dir):
        d.mkdir(parents=True)

    # Maven pom.xml
    (ws / "billing-api" / "pom.xml").write_text(
        """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <groupId>com.ensemble</groupId>
  <artifactId>billing-api</artifactId>
  <version>2.3.0</version>
  <properties>
    <java.version>21</java.version>
  </properties>
  <dependencies>
    <dependency>
      <groupId>com.oracle.database.jdbc</groupId>
      <artifactId>ojdbc11</artifactId>
    </dependency>
    <dependency>
      <groupId>com.google.cloud</groupId>
      <artifactId>google-cloud-pubsub</artifactId>
    </dependency>
  </dependencies>
</project>
""",
        encoding="utf-8",
    )

    # Spring application.properties (with secret redaction check)
    (res_dir / "application.properties").write_text(
        "spring.application.name=billing-api\n"
        "server.port=8080\n"
        "spring.datasource.url=jdbc:oracle:thin:@//exadata-scan.internal:1521/BILLPROD\n"
        "spring.datasource.password=do-not-store-secret\n"
        "billing.pubsub.topic=projects/demo-prod/topics/billing-invoice-events\n",
        encoding="utf-8",
    )

    # SpringBootApplication entry class
    (java_pkg / "BillingApiApplication.java").write_text(
        """package com.ensemble.billing;

import org.springframework.boot.autoconfigure.SpringBootApplication;

@SpringBootApplication
public class BillingApiApplication {
    public static void main(String[] args) {
        System.out.println("starting");
    }
}
""",
        encoding="utf-8",
    )

    # JPA Entity
    (java_pkg / "InvoiceEntity.java").write_text(
        """package com.ensemble.billing;

import jakarta.persistence.Entity;
import jakarta.persistence.Table;

@Entity
@Table(name = "BILLING.INVOICE")
public class InvoiceEntity {
    private Long id;
}
""",
        encoding="utf-8",
    )

    # JNI native bridge class
    (java_pkg / "NativeTaxEngine.java").write_text(
        """package com.ensemble.billing;

public class NativeTaxEngine {
    public native double computeNativeTax(double amount);
}
""",
        encoding="utf-8",
    )

    # Service using JDBC SQL, Pub/Sub, and JNI
    (java_pkg / "InvoiceService.java").write_text(
        """package com.ensemble.billing;

import org.springframework.stereotype.Service;

@Service
public class InvoiceService {
    private final NativeTaxEngine taxEngine;

    public InvoiceService(NativeTaxEngine taxEngine) {
        this.taxEngine = taxEngine;
    }

    public double processCharge(long invoiceId, double amount) {
        double tax = taxEngine.computeNativeTax(amount);
        String sql = "UPDATE BILLING.INVOICE SET AMOUNT = AMOUNT + ? WHERE INVOICE_ID = ?";
        String topic = "projects/demo-prod/topics/billing-invoice-events";
        return amount + tax;
    }
}
""",
        encoding="utf-8",
    )

    # REST Controller
    (java_pkg / "InvoiceController.java").write_text(
        """package com.ensemble.billing;

import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/v1/invoices")
public class InvoiceController {
    private final InvoiceService invoiceService;

    public InvoiceController(InvoiceService invoiceService) {
        this.invoiceService = invoiceService;
    }

    @PostMapping("/charge")
    public double charge(long id, double amt) {
        return invoiceService.processCharge(id, amt);
    }
}
""",
        encoding="utf-8",
    )

    # Native C JNI implementation
    (c_dir / "native_tax.c").write_text(
        """double apply_exadata_rate(double v) { return v * 0.0825; }

double Java_com_ensemble_billing_NativeTaxEngine_computeNativeTax(double amount) {
    return apply_exadata_rate(amount);
}
""",
        encoding="utf-8",
    )

    # GKE Deployment for Java microservice
    (gke_dir / "billing-api.yaml").write_text(
        """apiVersion: apps/v1
kind: Deployment
metadata:
  name: billing-api-deploy
  namespace: billing-prod
spec:
  replicas: 2
  template:
    spec:
      containers:
        - name: api
          image: us-central1-docker.pkg.dev/demo/billing/billing-api:2.3.0
""",
        encoding="utf-8",
    )

    # Oracle DDL & Pub/Sub Topic
    (oracle_dir / "invoice.sql").write_text(
        "CREATE TABLE BILLING.INVOICE (INVOICE_ID NUMBER PRIMARY KEY, AMOUNT NUMBER(12,2));\n",
        encoding="utf-8",
    )
    (pubsub_dir / "topics.json").write_text(
        json.dumps([{"name": "projects/demo-prod/topics/billing-invoice-events"}]),
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "workspace_roots", str(ws))
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "java_test.sqlite3"))
    init_db()

    summary = index_all_roots()
    assert summary["indexed"] == 11

    # 1. Java Maven module & Spring config inventory (password redacted!)
    java_inv = inventory(platform="java", item_type=None, q="", limit=20)["items"]
    pom_item = next(i for i in java_inv if i["item_type"] == "java_module")
    assert pom_item["name"] == "billing-api"
    assert pom_item["attributes"]["java_version"] == "21"
    assert "com.oracle.database.jdbc:ojdbc11" in pom_item["attributes"]["dependencies"]

    cfg_item = next(i for i in java_inv if i["item_type"] == "spring_config")
    assert "do-not-store-secret" not in json.dumps(cfg_item)
    assert "exadata-scan.internal:1521/BILLPROD" in cfg_item["attributes"]["oracle_jdbc_targets"]

    # 2. Cross-file Java call graph + JNI resolution into C!
    cg = call_graph(symbol="InvoiceController.charge", direction="callees", depth=4, limit=50)
    edges = cg["edges"]
    assert any(
        e["source"] == "InvoiceController.charge"
        and e["target"] == "InvoiceService.processCharge"
        and e["confidence"] == "resolved"
        for e in edges
    )
    assert any(
        e["source"] == "NativeTaxEngine.computeNativeTax"
        and e["relation"] == "jni_calls"
        and e["target"] == "Java_com_ensemble_billing_NativeTaxEngine_computeNativeTax"
        and e["confidence"] == "resolved"
        for e in edges
    )
    assert any(
        e["source"] == "Java_com_ensemble_billing_NativeTaxEngine_computeNativeTax"
        and e["target"] == "apply_exadata_rate"
        and e["confidence"] == "resolved"
        for e in edges
    )

    # 3. JPA @Table -> Oracle resolved mapping & GKE Deployment -> Java module
    maps_edges = graph(limit=50, confidence="resolved", relation="maps_table")["edges"]
    assert any(e["source"] == "InvoiceEntity" and e["target"] == "BILLING.INVOICE" for e in maps_edges)

    mod_edges = graph(limit=50, confidence=None, relation="runs_module")["edges"]
    assert any(e["source"] == "billing-api-deploy" and e["target"] == "billing-api" for e in mod_edges)

    # 4. Unified trace starting from HTTP REST endpoint spans Java -> JNI C -> Pub/Sub -> Oracle!
    tr = trace(start="POST /api/v1/invoices/charge", direction="downstream", max_hops=5, limit=100)
    code_names = {n["name"] for n in tr["layers"].get("code", [])}
    assert "InvoiceController.charge" in code_names
    assert "InvoiceService.processCharge" in code_names
    assert "Java_com_ensemble_billing_NativeTaxEngine_computeNativeTax" in code_names
    assert any("billing-invoice-events" in n["name"] for n in tr["layers"].get("pubsub", []))
    assert any("INVOICE" in n["name"] for n in tr["layers"].get("oracle", []))
