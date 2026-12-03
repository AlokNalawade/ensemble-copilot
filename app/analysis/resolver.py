"""Cross-file symbol resolution, header resolution, and call-graph queries."""
from __future__ import annotations

import json
import sqlite3
from collections import deque
from pathlib import Path
from typing import Any

from app.db import connect


def _norm(path_str: str) -> str:
    return path_str.replace("\\", "/").lower()


def _resolve_include_target(
    inc_target: str,
    source_path: str,
    include_dirs: list[str],
    indexed_paths: dict[str, str],
) -> str:
    """Resolve an #include target against source dir, compile_commands -I dirs, and indexed headers."""
    inc_norm = inc_target.replace("\\", "/")
    src_dir = Path(source_path).parent

    # 1. Relative to the including file's directory
    candidate_paths: list[Path] = [src_dir / inc_target]
    # 2. Relative to each -I / -isystem directory from compile_commands.json
    for idir in include_dirs:
        candidate_paths.append(Path(idir) / inc_target)

    for cand in candidate_paths:
        try:
            key = _norm(str(cand.resolve()))
        except OSError:
            key = _norm(str(cand))
        if key in indexed_paths:
            return indexed_paths[key]

    # 3. Fallback: unique suffix match among indexed documents (e.g. "ar/billing.h" or "billing.h")
    suffix = "/" + inc_norm.lower().lstrip("/")
    matches = [orig for norm_p, orig in indexed_paths.items() if norm_p.endswith(suffix)]
    if len(matches) == 1:
        return matches[0]
    return ""


def resolve_symbols(conn: sqlite3.Connection | None = None) -> dict[str, int]:
    """Resolve cross-file #include and C function call edges using indexed symbols & compile_units."""
    owns_conn = conn is None
    c = connect() if owns_conn else conn
    assert c is not None

    try:
        # Indexed documents map: normalized path -> stored path
        doc_rows = c.execute("SELECT path FROM documents").fetchall()
        indexed_paths: dict[str, str] = {_norm(r["path"]): r["path"] for r in doc_rows}

        # Compile units map: normalized file_path -> include_dirs
        cu_rows = c.execute("SELECT file_path, include_dirs FROM compile_units").fetchall()
        cu_includes: dict[str, list[str]] = {
            _norm(r["file_path"]): json.loads(r["include_dirs"] or "[]") for r in cu_rows
        }

        # 1. Resolve #include edges
        inc_edges = c.execute(
            "SELECT id, source_path, target FROM edges WHERE relation = 'includes'"
        ).fetchall()
        includes_resolved = 0
        file_included_headers: dict[str, set[str]] = {}

        for row in inc_edges:
            src_path = row["source_path"]
            inc_dirs = cu_includes.get(_norm(src_path), [])
            target_path = _resolve_include_target(row["target"], src_path, inc_dirs, indexed_paths)
            if target_path:
                c.execute(
                    "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                    (target_path, row["id"]),
                )
                includes_resolved += 1
                file_included_headers.setdefault(src_path, set()).add(target_path)

        # Build prototype map: header_path -> set of declared function names
        proto_rows = c.execute(
            "SELECT name, source_path FROM entities WHERE kind = 'c_prototype'"
        ).fetchall()
        header_prototypes: dict[str, set[str]] = {}
        for r in proto_rows:
            header_prototypes.setdefault(r["source_path"], set()).add(r["name"])

        # Build function definition map: fn_name -> list[(source_path, is_static)]
        fn_rows = c.execute(
            "SELECT name, source_path, detail FROM entities WHERE kind = 'c_function'"
        ).fetchall()
        fn_defs: dict[str, list[tuple[str, bool]]] = {}
        for r in fn_rows:
            is_static = False
            if r["detail"]:
                try:
                    is_static = bool(json.loads(r["detail"]).get("is_static", False))
                except json.JSONDecodeError:
                    is_static = False
            fn_defs.setdefault(r["name"], []).append((r["source_path"], is_static))

        # Build Java method & type definition maps for cross-file Java resolution
        java_method_defs: dict[str, list[str]] = {}
        java_short_methods: dict[str, list[tuple[str, str]]] = {}
        for r in c.execute("SELECT name, source_path FROM entities WHERE kind = 'java_method'").fetchall():
            java_method_defs.setdefault(r["name"], []).append(r["source_path"])
            if "." in r["name"]:
                short_m = r["name"].split(".", 1)[1]
                java_short_methods.setdefault(short_m, []).append((r["name"], r["source_path"]))

        # 2. Resolve AST call edges (C & Java)
        call_edges = c.execute(
            "SELECT id, source_path, target, detail FROM edges WHERE relation = 'calls'"
        ).fetchall()
        calls_resolved = 0
        calls_ambiguous = 0

        for row in call_edges:
            src_path = row["source_path"]
            callee = row["target"]

            # 2a. Java method call resolution
            if src_path.lower().endswith(".java"):
                j_paths = java_method_defs.get(callee, [])
                if len(j_paths) == 1:
                    c.execute(
                        "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                        (j_paths[0], row["id"]),
                    )
                    calls_resolved += 1
                    continue
                if len(j_paths) > 1:
                    same = [p for p in j_paths if p == src_path]
                    if same:
                        c.execute(
                            "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                            (same[0], row["id"]),
                        )
                        calls_resolved += 1
                        continue
                # Fallback: unqualified method name with unique definition
                if "." not in callee:
                    short_matches = java_short_methods.get(callee, [])
                    unique_paths = list(dict.fromkeys(p for _, p in short_matches))
                    if len(unique_paths) == 1:
                        c.execute(
                            "UPDATE edges SET target = ?, target_path = ?, confidence = 'resolved' WHERE id = ?",
                            (short_matches[0][0], unique_paths[0], row["id"]),
                        )
                        calls_resolved += 1
                        continue
                continue

            # 2b. C function call resolution
            defs = fn_defs.get(callee, [])
            if not defs:
                continue

            # Priority 1: Definition in the same translation unit (static or non-static)
            same_file = [p for p, _ in defs if p == src_path]
            if same_file:
                c.execute(
                    "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                    (same_file[0], row["id"]),
                )
                calls_resolved += 1
                continue

            # External definitions only (non-static)
            extern_defs = [p for p, is_static in defs if not is_static]
            if not extern_defs:
                continue

            if len(extern_defs) == 1:
                c.execute(
                    "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                    (extern_defs[0], row["id"]),
                )
                calls_resolved += 1
                continue

            # Disambiguate using included headers (e.g., same directory/stem as an included header declaring callee)
            inc_headers = file_included_headers.get(src_path, set())
            declaring_headers = [h for h in inc_headers if callee in header_prototypes.get(h, set())]
            matched_by_header: list[str] = []
            for h in declaring_headers:
                h_stem = Path(h).stem.lower()
                h_dir = Path(h).parent
                for def_p in extern_defs:
                    dp = Path(def_p)
                    if dp.stem.lower() == h_stem or dp.parent == h_dir:
                        matched_by_header.append(def_p)
            matched_by_header = list(dict.fromkeys(matched_by_header))

            if len(matched_by_header) == 1:
                c.execute(
                    "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                    (matched_by_header[0], row["id"]),
                )
                calls_resolved += 1
            else:
                candidates = matched_by_header or extern_defs
                c.execute(
                    "UPDATE edges SET target_path = '', confidence = 'ambiguous', detail = ? WHERE id = ?",
                    (json.dumps({"candidates": candidates[:8]}), row["id"]),
                )
                calls_ambiguous += 1

        # 3. Cross-inventory resolution (GKE Services -> Workloads, Pub/Sub, systemd, Oracle)
        platform_links_resolved = _resolve_platform_links(c)

        if owns_conn:
            c.commit()
        return {
            "includes_resolved": includes_resolved,
            "calls_resolved": calls_resolved,
            "calls_ambiguous": calls_ambiguous,
            "platform_links_resolved": platform_links_resolved,
        }
    finally:
        if owns_conn:
            c.close()


def _resolve_platform_links(c: sqlite3.Connection) -> int:
    """Resolve cross-file links across GKE, VM/systemd, Pub/Sub, and Oracle inventory items."""
    resolved_count = 0

    # 3a. GKE Service selector -> Workload pod_labels
    inv_rows = c.execute(
        "SELECT platform, item_type, name, namespace_or_schema, source_path, start_line, attributes "
        "FROM inventory_items WHERE platform = 'gke'"
    ).fetchall()
    services: list[tuple[str, str, str, int, dict[str, Any]]] = []
    workloads: list[tuple[str, str, str, dict[str, Any]]] = []
    for r in inv_rows:
        try:
            attrs = json.loads(r["attributes"] or "{}")
        except json.JSONDecodeError:
            attrs = {}
        if r["item_type"] == "Service" and isinstance(attrs.get("selector"), dict) and attrs["selector"]:
            services.append((r["name"], r["namespace_or_schema"], r["source_path"], r["start_line"] or 0, attrs["selector"]))
        elif r["item_type"] in ("Deployment", "StatefulSet", "DaemonSet", "Pod"):
            pod_labels = attrs.get("pod_labels") or attrs.get("labels") or {}
            if isinstance(pod_labels, dict) and pod_labels:
                workloads.append((r["name"], r["namespace_or_schema"], r["source_path"], pod_labels))

    for svc_name, svc_ns, svc_path, svc_line, selector in services:
        for wl_name, wl_ns, wl_path, pod_labels in workloads:
            if svc_ns == wl_ns and all(pod_labels.get(k) == v for k, v in selector.items()):
                c.execute(
                    "INSERT OR IGNORE INTO edges"
                    "(source, relation, target, source_path, line, confidence, target_path, detail) "
                    "VALUES(?, 'selects_workload', ?, ?, ?, 'resolved', ?, ?)",
                    (svc_name, wl_name, svc_path, svc_line, wl_path, json.dumps(selector, sort_keys=True)),
                )
                resolved_count += 1

    # 3b. Resolve Pub/Sub, systemd, and Oracle target_path references
    target_lookup: dict[str, str] = {}
    ent_rows = c.execute(
        "SELECT name, kind, source_path FROM entities "
        "WHERE kind IN ("
        "'pubsub_topic', 'pubsub_subscription', 'systemd_service', "
        "'oracle_object', 'oracle_routine', 'oracle_package', 'oracle_synonym', "
        "'k8s_configmap', 'k8s_service', 'k8s_deployment', "
        "'java_class', 'java_interface', 'java_record', 'c_function', "
        "'python_function', 'python_class', 'cobol_program', 'cobol_copybook', "
        "'tuxedo_service', 'tuxedo_server', 'weblogic_datasource', 'weblogic_app', 'weblogic_ejb', "
        "'shell_script', 'perl_script'"
        ")"
    ).fetchall()
    c_fn_lookup: dict[str, tuple[str, str]] = {}
    tux_svc_lookup: dict[str, str] = {}
    for r in ent_rows:
        name = r["name"]
        src = r["source_path"]
        if r["kind"] == "c_function":
            c_fn_lookup.setdefault(name.lower(), (name, src))
            target_lookup.setdefault(name.lower(), src)
            continue
        if r["kind"] == "tuxedo_service":
            # Prefer C/Pro*C TPSVCINFO implementation over config declarations
            if src.lower().endswith((".c", ".pc")):
                tux_svc_lookup[name.lower()] = src
            else:
                tux_svc_lookup.setdefault(name.lower(), src)
        target_lookup.setdefault(name.lower(), src)
        if "/" in name:
            short = name.rsplit("/", 1)[-1].lower()
            target_lookup.setdefault(short, src)
        if "." in name and r["kind"].startswith("oracle_"):
            short_obj = name.split(".", 1)[1].lower()
            target_lookup.setdefault(short_obj, src)

    # Resolve Tuxedo service calls & WTC bridges to C TPSVCINFO implementation or Tuxedo service config
    tux_edges = c.execute(
        "SELECT id, target FROM edges WHERE relation IN ('calls_tuxedo_service', 'bridges_tuxedo_service') AND (target_path IS NULL OR target_path = '')"
    ).fetchall()
    for r in tux_edges:
        tlow = r["target"].lower()
        tpath = tux_svc_lookup.get(tlow) or (c_fn_lookup[tlow][1] if tlow in c_fn_lookup else "")
        if tpath:
            c.execute(
                "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                (tpath, r["id"]),
            )
            resolved_count += 1

    # Resolve Java JNI native methods -> C functions (Java_<pkg>_<Class>_<method> or exact <method>)
    jni_edges = c.execute(
        "SELECT id, source, target FROM edges WHERE relation = 'jni_calls' AND (target_path IS NULL OR target_path = '')"
    ).fetchall()
    for r in jni_edges:
        m_low = r["target"].lower()
        cls_low = r["source"].split(".", 1)[0].lower() if "." in r["source"] else ""
        matched_c: tuple[str, str] | None = c_fn_lookup.get(m_low)
        if matched_c is None:
            for cname_low, (orig_c, c_path) in c_fn_lookup.items():
                if cname_low.startswith("java_") and cname_low.endswith(f"_{m_low}") and (not cls_low or cls_low in cname_low):
                    matched_c = (orig_c, c_path)
                    break
        if matched_c is not None:
            c.execute(
                "UPDATE edges SET target = ?, target_path = ?, confidence = 'resolved' WHERE id = ?",
                (matched_c[0], matched_c[1], r["id"]),
            )
            resolved_count += 1

    link_relations = (
        "subscribes_to",
        "dead_letters_to",
        "references_pubsub",
        "publishes_to",
        "consumes_from",
        "triggers",
        "depends_on",
        "uses_configmap",
        "routes_to",
        "scales",
        "reads_table",
        "writes_table",
        "calls_routine",
        "aliases",
        "references_table",
        "indexes_table",
        "triggers_on",
        "scans_object",
        "exec_sql",
        "calls_sql",
        "maps_table",
        "extends",
        "implements",
        "instantiates",
        "copies_copybook",
        "sources_script",
        "runs_sql_script",
        "uses_datasource",
        "deployed_to",
    )
    placeholders = ",".join("?" for _ in link_relations)
    edge_rows = c.execute(
        f"SELECT id, target FROM edges WHERE relation IN ({placeholders}) AND (target_path IS NULL OR target_path = '')",
        link_relations,
    ).fetchall()

    for r in edge_rows:
        tgt = r["target"]
        matched_path = target_lookup.get(tgt.lower())
        if not matched_path and "/" in tgt:
            matched_path = target_lookup.get(tgt.rsplit("/", 1)[-1].lower())
        if not matched_path and "." in tgt:
            matched_path = target_lookup.get(tgt.split(".", 1)[1].lower())
        if matched_path:
            c.execute(
                "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                (matched_path, r["id"]),
            )
            resolved_count += 1

    # 3c. Link deployed workloads / VMs / systemd / cron to C/Pro*C source modules & entry functions
    c_docs = c.execute(
        "SELECT path FROM documents WHERE kind IN ('c_source', 'proc_c')"
    ).fetchall()
    stem_to_cfiles: dict[str, list[str]] = {}
    for row in c_docs:
        p = Path(row["path"])
        stem_norm = p.stem.lower().replace("-", "_")
        stem_to_cfiles.setdefault(stem_norm, []).append(row["path"])

    # Map each C file -> entry function (prefer 'main', else first non-static function)
    c_file_entries: dict[str, str] = {}
    c_fn_rows = c.execute(
        "SELECT name, source_path, detail FROM entities WHERE kind = 'c_function' ORDER BY start_line ASC"
    ).fetchall()
    for r in c_fn_rows:
        sp = r["source_path"]
        fn = r["name"]
        if fn == "main":
            c_file_entries[sp] = "main"
        elif sp not in c_file_entries:
            is_static = False
            if r["detail"]:
                try:
                    is_static = bool(json.loads(r["detail"]).get("is_static", False))
                except json.JSONDecodeError:
                    is_static = False
            if not is_static:
                c_file_entries[sp] = fn

    # Match runs_command edges -> C/Pro*C module (exact/normalized stem -> resolved)
    workloads_linked: set[str] = set()
    cmd_edges = c.execute(
        "SELECT id, source, target, source_path, line FROM edges WHERE relation = 'runs_command'"
    ).fetchall()
    for r in cmd_edges:
        bin_stem = Path(r["target"]).stem.lower().replace("-", "_")
        matches = stem_to_cfiles.get(bin_stem, [])
        if len(matches) == 1:
            c_path = matches[0]
            c_name = Path(c_path).name
            c.execute(
                "UPDATE edges SET target_path = ?, confidence = 'resolved' WHERE id = ?",
                (c_path, r["id"]),
            )
            c.execute(
                "INSERT OR IGNORE INTO edges"
                "(source, relation, target, source_path, line, confidence, target_path, detail) "
                "VALUES(?, 'runs_module', ?, ?, ?, 'resolved', ?, 'matched_by_command')",
                (r["source"], c_name, r["source_path"], r["line"] or 0, c_path),
            )
            workloads_linked.add(r["source"])
            resolved_count += 1
            entry_fn = c_file_entries.get(c_path)
            if entry_fn:
                c.execute(
                    "INSERT OR IGNORE INTO edges"
                    "(source, relation, target, source_path, line, confidence, target_path, detail) "
                    "VALUES(?, 'entry_point', ?, ?, 1, 'resolved', ?, 'module_entry')",
                    (c_name, entry_fn, c_path, c_path),
                )
                resolved_count += 1

    # Fallback: match uses_image edges -> C/Pro*C module by image repo name (heuristic)
    img_edges = c.execute(
        "SELECT source, target, source_path, line FROM edges WHERE relation = 'uses_image'"
    ).fetchall()
    for r in img_edges:
        if r["source"] in workloads_linked:
            continue
        repo_part = r["target"].split("@", 1)[0].split(":", 1)[0].rsplit("/", 1)[-1]
        repo_norm = repo_part.lower().replace("-", "_")
        matches = stem_to_cfiles.get(repo_norm, [])
        if not matches:
            # Check substring match only if unique
            sub_matches = [
                paths[0]
                for stem, paths in stem_to_cfiles.items()
                if len(paths) == 1 and (stem == repo_norm or (len(repo_norm) >= 4 and repo_norm in stem))
            ]
            if len(sub_matches) == 1:
                matches = sub_matches
        if len(matches) == 1:
            c_path = matches[0]
            c_name = Path(c_path).name
            c.execute(
                "INSERT OR IGNORE INTO edges"
                "(source, relation, target, source_path, line, confidence, target_path, detail) "
                "VALUES(?, 'runs_module', ?, ?, ?, 'heuristic', ?, ?)",
                (r["source"], c_name, r["source_path"], r["line"] or 0, c_path, f"matched_from_image:{repo_part}"),
            )
            entry_fn = c_file_entries.get(c_path)
            if entry_fn:
                c.execute(
                    "INSERT OR IGNORE INTO edges"
                    "(source, relation, target, source_path, line, confidence, target_path, detail) "
                    "VALUES(?, 'entry_point', ?, ?, 1, 'resolved', ?, 'module_entry')",
                    (c_name, entry_fn, c_path, c_path),
                )
            resolved_count += 1

    # 3d. Link GKE/VM workloads to Java modules (pom.xml / Gradle / @SpringBootApplication)
    java_mods = c.execute(
        "SELECT name, source_path FROM entities WHERE kind = 'java_module'"
    ).fetchall()
    java_mod_map: dict[str, tuple[str, str]] = {}
    for r in java_mods:
        java_mod_map[r["name"].lower().replace("-", "_")] = (r["name"], r["source_path"])

    # Also map Spring Boot application classes by their module dir
    spring_boot_apps: list[tuple[str, str]] = []
    for r in c.execute("SELECT name, source_path, detail FROM entities WHERE kind = 'java_class'").fetchall():
        if r["detail"] and "SpringBootApplication" in r["detail"]:
            spring_boot_apps.append((r["name"], r["source_path"]))

    if java_mod_map:
        for r in img_edges:
            if r["source"] in workloads_linked:
                continue
            repo_part = r["target"].split("@", 1)[0].split(":", 1)[0].rsplit("/", 1)[-1]
            repo_norm = repo_part.lower().replace("-", "_")
            matched_mod = java_mod_map.get(repo_norm)
            if not matched_mod:
                cands = [v for k, v in java_mod_map.items() if len(repo_norm) >= 4 and (repo_norm in k or k in repo_norm)]
                if len(cands) == 1:
                    matched_mod = cands[0]
            if matched_mod:
                mod_name, mod_path = matched_mod
                c.execute(
                    "INSERT OR IGNORE INTO edges"
                    "(source, relation, target, source_path, line, confidence, target_path, detail) "
                    "VALUES(?, 'runs_module', ?, ?, ?, 'heuristic', ?, ?)",
                    (r["source"], mod_name, r["source_path"], r["line"] or 0, mod_path, f"matched_java_module:{repo_part}"),
                )
                mod_dir = str(Path(mod_path).parent).lower()
                for app_cls, app_path in spring_boot_apps:
                    if str(Path(app_path)).lower().startswith(mod_dir):
                        c.execute(
                            "INSERT OR IGNORE INTO edges"
                            "(source, relation, target, source_path, line, confidence, target_path, detail) "
                            "VALUES(?, 'entry_point', ?, ?, 1, 'resolved', ?, 'spring_boot_app')",
                            (mod_name, f"{app_cls}.main", mod_path, app_path),
                        )
                resolved_count += 1

    return resolved_count


def get_call_graph(
    symbol: str,
    direction: str = "both",
    depth: int = 2,
    limit: int = 100,
) -> dict[str, Any]:
    """Traverse AST/resolved call edges upstream (callers) and/or downstream (callees)."""
    term = symbol.strip()
    if not term:
        return {"error": "symbol is required"}

    direction = direction.lower()
    if direction not in ("callers", "callees", "both"):
        direction = "both"
    max_depth = max(1, min(int(depth), 5))
    max_edges = max(1, min(int(limit), 300))

    call_relations = ("calls", "calls_indirect", "exec_sql", "calls_sql", "jni_calls", "exposes_endpoint", "may_call")
    placeholders = ",".join("?" for _ in call_relations)

    with connect() as c:
        # Resolve starting symbols (exact match preferred, fallback to substring)
        exact = c.execute(
            "SELECT DISTINCT name FROM entities WHERE name = ? AND kind IN ('c_function', 'c_prototype', 'java_method', 'java_class', 'java_interface', 'oracle_routine')",
            (term,),
        ).fetchall()
        if exact:
            seeds = [r["name"] for r in exact]
        else:
            like_rows = c.execute(
                "SELECT DISTINCT name FROM entities WHERE name LIKE ? AND kind IN ('c_function', 'c_prototype', 'java_method', 'java_class', 'java_interface', 'oracle_routine') LIMIT 10",
                (f"%{term}%",),
            ).fetchall()
            seeds = [r["name"] for r in like_rows] or [term]

        collected_edges: list[dict[str, Any]] = []
        seen_edge_keys: set[tuple[str, str, str, str, int]] = set()
        involved_symbols: set[str] = set(seeds)

        def _bfs(start_nodes: list[str], traverse_out: bool) -> None:
            queue: deque[tuple[str, int]] = deque((s, 0) for s in start_nodes)
            visited: set[str] = set(start_nodes)
            while queue and len(collected_edges) < max_edges:
                curr, dist = queue.popleft()
                if dist >= max_depth:
                    continue
                if traverse_out:
                    rows = c.execute(
                        f"SELECT source, relation, target, source_path, line, confidence, target_path, detail "
                        f"FROM edges WHERE source = ? AND relation IN ({placeholders}) LIMIT ?",
                        (curr, *call_relations, max_edges - len(collected_edges)),
                    ).fetchall()
                else:
                    rows = c.execute(
                        f"SELECT source, relation, target, source_path, line, confidence, target_path, detail "
                        f"FROM edges WHERE target = ? AND relation IN ({placeholders}) LIMIT ?",
                        (curr, *call_relations, max_edges - len(collected_edges)),
                    ).fetchall()

                for r in rows:
                    key = (r["source"], r["relation"], r["target"], r["source_path"], r["line"] or 0)
                    if key in seen_edge_keys:
                        continue
                    seen_edge_keys.add(key)
                    collected_edges.append(dict(r))
                    involved_symbols.add(r["source"])
                    involved_symbols.add(r["target"])
                    nxt = r["target"] if traverse_out else r["source"]
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append((nxt, dist + 1))

        if direction in ("callees", "both"):
            _bfs(seeds, traverse_out=True)
        if direction in ("callers", "both"):
            _bfs(seeds, traverse_out=False)

        # Hydrate symbol metadata (location, signature, c_standard)
        nodes: list[dict[str, Any]] = []
        if involved_symbols:
            sym_placeholders = ",".join("?" for _ in involved_symbols)
            ent_rows = c.execute(
                f"SELECT e.name, e.kind, e.source_path, e.start_line, e.end_line, e.signature, e.detail, "
                f"cu.c_standard "
                f"FROM entities e "
                f"LEFT JOIN compile_units cu ON lower(replace(cu.file_path, '\\', '/')) = lower(replace(e.source_path, '\\', '/')) "
                f"WHERE e.name IN ({sym_placeholders}) "
                f"ORDER BY e.name, e.kind",
                tuple(involved_symbols),
            ).fetchall()
            for r in ent_rows:
                nodes.append(
                    {
                        "name": r["name"],
                        "kind": r["kind"],
                        "source_path": r["source_path"],
                        "start_line": r["start_line"],
                        "end_line": r["end_line"],
                        "signature": r["signature"],
                        "c_standard": r["c_standard"] or "",
                    }
                )

    return {
        "seeds": seeds,
        "direction": direction,
        "depth": max_depth,
        "nodes": nodes,
        "edges": collected_edges,
    }
