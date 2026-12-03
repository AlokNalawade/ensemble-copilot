# Ensemble Copilot v2 — local-first engineering assistant

A safe starter for understanding a C-based telecom billing/AR application deployed across GKE, Compute Engine VMs, Oracle Exadata and Google Cloud Pub/Sub.

## What this version does
- Runs a local FastAPI service bound to `127.0.0.1` by default.
- Ingests explicitly approved local workspace files (C/C headers, SQL, YAML, JSON, shell, config, Markdown, logs).
- Extracts basic symbols and references from C source, SQL objects, Kubernetes manifests and Pub/Sub configuration exports.
- Stores indexed documents and extracted entities/relationships in SQLite.
- Provides search and a preliminary dependency graph API.
- Exposes read-only knowledge tools to Continue through a local MCP stdio bridge.
- Does **not** connect to GCP, Oracle, production systems, or any cloud LLM.
- Does **not** modify source files or infrastructure.

This is an engineering foundation, not yet a production-ready code intelligence engine. C parsing is intentionally conservative and regex-based; replace/augment it with Clang LibTooling or Tree-sitter in the next phase.

## Requirements
- Python 3.11 or newer (Python 3.13 may require package compatibility checks)
- Windows, macOS or Linux

## Setup (Windows PowerShell)
```powershell
py -3.11 -m venv .venv
.\\.venv\\Scripts\\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```

## Configure
Edit `.env`:
- `WORKSPACE_ROOTS`: semicolon-separated absolute directories that may be indexed.
- `HOST`: keep `127.0.0.1` for local-only use.
- `MAX_FILE_BYTES`: skip oversized files.

Only add employer-owned code or documents if your employer has explicitly approved storing them on this personal device. Start with synthetic examples or sanitized exports. Never index credentials, private keys, customer data, production dumps, or secrets.

## Run
```powershell
.\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8787
```
- **Local Web Console (zero CDN / 100% offline):** open `http://127.0.0.1:8787/`
- **Swagger API docs:** open `http://127.0.0.1:8787/docs`

## CLI (no server required)
You can also index and query directly from PowerShell:
```powershell
.\.venv\Scripts\python.exe -m app.cli index --all
.\.venv\Scripts\python.exe -m app.cli index billing-app/src
.\.venv\Scripts\python.exe -m app.cli stats
.\.venv\Scripts\python.exe -m app.cli search invoice
.\.venv\Scripts\python.exe -m app.cli call-graph calculate_invoice --direction both --depth 2
.\.venv\Scripts\python.exe -m app.cli compile-units
```

## First workflow
1. Put approved sample files under a directory you control.
2. Add that directory to `WORKSPACE_ROOTS`.
3. Call `POST /index` with `{"path": "sample"}` where `sample` is a path relative to an approved root.
4. Search using `GET /search?q=invoice`.
5. Inspect `GET /graph` for extracted entities and edges.

## API
- `GET /health`
- `POST /index` — index one approved directory or file path (automatically ingests `compile_commands.json` if present and resolves cross-file symbols)
- `POST /compile-db` — explicitly ingest a `compile_commands.json` file
- `GET /compile-units?q=...&limit=...` — inspect C standards, `-I` include dirs, `-D` defines, and compiler flags
- `GET /search?q=...&kind=...&limit=...`
- `GET /search/hybrid?q=...&kind=...&limit=8` — Phase 5 hybrid FTS5 + local Ollama vector search with RRF reranking and `path:start-end` citations
- `POST /embeddings/build` — build local Ollama (`nomic-embed-text`) embeddings for indexed chunks
- `GET /graph?limit=...&confidence=...&relation=...`
- `GET /call-graph?symbol=...&direction=both&depth=2&limit=100` — traverse AST and resolved C/Java call graph
- `GET /inventory?platform=gke|vm|pubsub|oracle|java|tuxedo|weblogic|cobol&item_type=...&q=...` — query structured offline platform inventory
- `GET /trace?start=...&direction=both&max_hops=4&limit=120` — evidence-backed cross-layer transaction trace
- `GET /process-map?q=...&limit=80` — billing/AR business-process map with messaging topology, Oracle plan alerts, and Mermaid flowchart
- `POST /analyze/static` — read-only `clang-tidy` check against an approved local `.c`/`.h` file (when installed)
- `GET /stats`

## Current extraction coverage
| Area | Extracted now | Not yet implemented |
|---|---|---|
| C / Pro*C | Tree-sitter AST: functions, prototypes, structs/unions/enums, typedefs, macros, globals, includes, line numbers, function-scoped call graph (`calls` / `calls_indirect`), cross-file symbol & include resolution, `compile_commands.json` standards/flags, Pro*C `EXEC SQL` + inline OCI SQL, Pub/Sub literals, Tuxedo `TPSVCINFO`/`tpcall`/`tpadvertise`/`tpenqueue`, read-only `clang-tidy` adapter | Full preprocessor macro expansion, interprocedural data-flow |
| Java | Tree-sitter AST: packages, imports, classes/interfaces/enums/records (`extends`/`implements`), methods, receiver-typed cross-file call graph, Spring MVC/JAX-RS REST endpoints, JPA `@Entity`/`@Table`/`@Query`, JDBC SQL, Pub/Sub literals, JNI `native` → C bridge & Tuxedo WTC/Jolt `tpcall` resolution, Maven `pom.xml`, Gradle, Spring `application*.properties/yaml` | Full bytecode/reflection resolution |
| Python | Stdlib AST: classes, functions/async functions, FastAPI/Flask endpoints, imports, calls, inline SQL & Pub/Sub literals | Dynamic runtime dispatch |
| COBOL | Programs (`PROGRAM-ID`), `COPY` copybooks, `CALL` subprograms, `01`/`05`/`10`/`77` data record structures, `EXEC SQL ... END-EXEC` | Full Procedure Division control-flow AST |
| Tuxedo | `ubbconfig` (`*GROUPS`, `*SERVERS`, `*SERVICES`), `dmconfig` (`*DM_LOCAL_SERVICES`, `*DM_REMOTE_SERVICES`), FML/FML32 field tables, cross-linked to C `TPSVCINFO` & Java/WebLogic WTC | Live `tmadmin` runtime metrics |
| WebLogic | `config.xml` (domains, servers, clusters, app deployments, WTC bridges), `*-jdbc.xml`, `*-jms.xml`, `weblogic.xml`, `weblogic-ejb-jar.xml` | Live WLST / JMX metrics |
| Shell & Perl | `.sh`/`.ksh`/`.bash` functions, `source`, binary/`java -jar`/`sqlplus` calls, inline SQL; `.pl`/`.pm` packages, `use`, `sub`, `system()`, DBI SQL | Dynamic `eval`/runtime command construction |
| Oracle SQL | Tables/FKs, views/materialized views, synonyms, indexes, sequences, triggers, PL/SQL package specs/bodies & nested routines (reads/writes/calls), sanitized `DBMS_XPLAN` explain plans with FTS detection | Full PL/SQL AST, runtime telemetry |
| GKE | Multi-doc / `List` manifests (`Deployment`, `StatefulSet`, `DaemonSet`, `Job`, `CronJob`, `Service`, `Ingress`, `ConfigMap`, `HPA`, redacted `Secret` keys), Helm `values*.yaml`, Service→Workload selector resolution | Cluster discovery, live state |
| Pub/Sub | Topics, subscriptions, DLQ policies, retry/backoff policies, push endpoints, IAM role bindings, cross-file topic resolution | Runtime message tracing and delivery telemetry |
| VMs | Sanitized GCE VM JSON/YAML exports, `systemd` `.service`/`.timer` units, `crontab` batch schedules, timer→service resolution | Live inventory, OS/process inspection |

## Safety model
See `docs/SECURITY.md`. This version has no authentication because it is loopback-only. Do not expose it to a LAN, VPN, reverse proxy or public interface. Before any shared deployment, add authentication, authorization, audit logging, encrypted storage, secrets scanning and organization-approved controls.
"# ensemble-copilot" 
