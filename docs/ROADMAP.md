# Roadmap

## Phase 1 — delivered foundation
- Local-only API and SQLite index
- Approved-root path guard
- C / SQL / YAML / JSON / documentation extraction
- Search, stats and heuristic graph

## Phase 2 — deeper code intelligence (implemented)
- Tree-sitter C AST parser (functions, prototypes, structs/unions/enums, typedefs, macros, globals, Pro*C `EXEC SQL`, exact line numbers)
- Compile database ingestion (`compile_commands.json`)
- Cross-file symbol & header resolution and multi-hop call graph (`/call-graph`, MCP `get_call_graph`)
- C language standard and compiler flags awareness (`/compile-units`, MCP `get_compile_info`)
- Read-only static analysis adapter (`clang-tidy` via `/analyze/static`), only against approved local files

## Phase 3 — platform inventory importers (implemented, offline first)
- GKE: sanitized `kubectl get ... -o yaml` exports (`List` & multi-doc), manifests (Deployment/StatefulSet/DaemonSet/Job/CronJob/Service/Ingress/ConfigMap/HPA + redacted Secret key refs), Helm `values*.yaml`
- VMs: approved Compute Engine JSON/YAML exports, `systemd` `.service`/`.timer` units, `crontab`/batch schedules
- Pub/Sub: topic/subscription/IAM/dead-letter/retry/push configuration exports
- Oracle Exadata: schema DDL (tables/FKs, views, materialized views, synonyms, indexes, sequences, triggers), PL/SQL package specs/bodies & routines, sanitized `DBMS_XPLAN` explain plans
- Cross-inventory resolution (GKE Service→Workload, Pub/Sub topic/DLQ links, `systemd` timer→service, Oracle table/synonym/routine links), `GET /inventory`, CLI `inventory`, and MCP `query_platform_inventory`

## Phase 4 — unified transaction tracing (implemented)
- Link C / Pro*C entry points to SQL routines/tables (Pro*C `EXEC SQL` + inline OCI SQL strings + Oracle synonyms)
- Link Pub/Sub publishers and consumers (GKE, Helm, C) to topics, subscriptions, DLQs, and push endpoints
- Link deployed GKE/VM/systemd/cron workloads and container images to C/Pro*C source modules & scoped `main()` entry points
- Build business-process maps for billing and AR (`GET /process-map`, CLI `process-map`, MCP `get_business_process_map`) with Mermaid flowcharts and Oracle explain-plan alerts
- Evidence-backed cross-layer traces (`GET /trace`, CLI `trace`, MCP `trace_transaction`) with `source_path:line`, confidence counts, and explicit gap reporting

## Phase 5 — local LLM and retrieval (implemented)
- Ollama local chat & embedding adapters (`qwen3.8:27b` + `nomic-embed-text`), loopback-guarded with zero cloud fallback
- Line-numbered document chunking (`chunks` table), local cosine similarity vectors, and hybrid FTS5 + vector Reciprocal Rank Fusion (RRF) reranker (`GET /search/hybrid`, `POST /embeddings/build`, CLI `embed` / `hybrid-search`, MCP `semantic_search_knowledge`)
- Exact `path:start-end` retrieval citations with graceful lexical fallback when Ollama is offline
- Prompt-injection-resistant `UNTRUSTED_INDEXED_DATA` boundary framing for all tool outputs
- Strictly read-only assistant and MCP allowlist; human approval required before any generated code is applied

## Phase 6 — organization-approved integrations
- Read-only integrations only after security review
- Separate identity and least-privilege scopes for GCP and Oracle
- Audit logs, allowlisted egress, secrets management and data retention
- No production writes or autonomous operations
