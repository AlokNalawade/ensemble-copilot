import re
from pathlib import Path

from app.analysis.c_ast import extract_c_ast
from app.analysis.importers.gke import import_gke
from app.analysis.importers.java_build import import_gradle, import_maven_pom, import_spring_config
from app.analysis.importers.oracle import import_explain_plan, import_oracle_sql
from app.analysis.importers.pubsub import import_pubsub
from app.analysis.importers.vm import import_vm
from app.analysis.importers.weblogic import import_weblogic_xml
from app.analysis.java_ast import extract_java_ast
from app.analysis.models import EntityRecord, ExtractionResult
from app.analysis.python_ast import extract_python_ast
from app.analysis.shell_perl import extract_perl, extract_shell
from app.analysis.tuxedo_cobol import extract_cobol, import_fml_table, import_tuxedo_config

EXT_KIND = {
    ".c": "c_source",
    ".h": "c_header",
    ".pc": "proc_c",
    ".java": "java_source",
    ".py": "python_source",
    ".cbl": "cobol",
    ".cob": "cobol",
    ".cpy": "cobol",
    ".ubb": "tuxedo_config",
    ".dmcfg": "tuxedo_config",
    ".fml": "tuxedo_fml",
    ".fml32": "tuxedo_fml",
    ".pl": "perl",
    ".pm": "perl",
    ".sh": "shell",
    ".ksh": "shell",
    ".bash": "shell",
    ".properties": "properties",
    ".xml": "xml",
    ".gradle": "gradle",
    ".sql": "sql",
    ".pls": "sql",
    ".pks": "sql",
    ".pkb": "sql",
    ".ddl": "sql",
    ".plan": "explain_plan",
    ".service": "systemd_unit",
    ".timer": "systemd_unit",
    ".cron": "cron",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".conf": "config",
    ".ini": "config",
    ".md": "documentation",
    ".txt": "text",
    ".log": "log",
}
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", "vendor", "target", "build"}
SKIP_NAMES = {".env", "id_rsa", "id_ed25519", "credentials.json"}


def classify(path: Path) -> str | None:
    lower_name = path.name.lower()
    if path.name in SKIP_NAMES:
        return None
    if lower_name == "compile_commands.json":
        return "compile_db"
    if "crontab" in lower_name:
        return "cron"
    if lower_name.endswith(".gradle.kts"):
        return "gradle"
    if "ubbconfig" in lower_name or "dmconfig" in lower_name:
        return "tuxedo_config"
    if "fldtbl" in lower_name:
        return "tuxedo_fml"
    return EXT_KIND.get(path.suffix.lower())


def _line_for_offset(content: str, offset: int) -> int:
    return content.count("\n", 0, offset) + 1


def _extract_generic_text_resources(content: str, path: str) -> ExtractionResult:
    result = ExtractionResult()
    for m in re.finditer(
        r'(?im)^\s*(?:kind|name|topic|subscription)\s*:\s*["\']?([A-Za-z0-9._/-]+)',
        content,
    ):
        line = _line_for_offset(content, m.start())
        result.entities.append(
            EntityRecord(name=m.group(1), kind="cloud_resource", source_path=path, start_line=line, end_line=line)
        )
    for m in re.finditer(
        r"(?i)\b(?:projects/[^/\s]+/topics/[\w.-]+|projects/[^/\s]+/subscriptions/[\w.-]+)\b",
        content,
    ):
        line = _line_for_offset(content, m.start())
        result.entities.append(
            EntityRecord(name=m.group(0), kind="pubsub_resource", source_path=path, start_line=line, end_line=line)
        )
    for m in re.finditer(r'(?im)^\s*image:\s*["\']?([^\s"\']+)', content):
        line = _line_for_offset(content, m.start())
        result.entities.append(
            EntityRecord(name=m.group(1), kind="container_image", source_path=path, start_line=line, end_line=line)
        )
    return result


def extract_rich(content: str, kind: str, path: str) -> ExtractionResult:
    if kind in ("c_source", "c_header", "proc_c"):
        return extract_c_ast(content, path, kind=kind)

    if kind == "java_source":
        return extract_java_ast(content, path)

    if kind == "python_source":
        return extract_python_ast(content, path)

    if kind == "cobol":
        return extract_cobol(content, path)

    if kind == "tuxedo_config":
        return import_tuxedo_config(content, path)

    if kind == "tuxedo_fml":
        return import_fml_table(content, path)

    if kind == "shell":
        return extract_shell(content, path)

    if kind == "perl":
        return extract_perl(content, path)

    if kind == "xml":
        if Path(path).name.lower() == "pom.xml":
            return import_maven_pom(content, path)
        return import_weblogic_xml(content, path)

    if kind == "gradle":
        return import_gradle(content, path)

    if kind == "properties":
        return import_spring_config(content, kind, path)

    if kind == "sql":
        return import_oracle_sql(content, path)

    if kind == "explain_plan":
        return import_explain_plan(content, path)

    if kind in ("systemd_unit", "cron"):
        return import_vm(content, kind, path)

    if kind in ("yaml", "json"):
        result = ExtractionResult()
        result.merge(import_gke(content, kind, path))
        result.merge(import_pubsub(content, kind, path))
        result.merge(import_vm(content, kind, path))
        result.merge(import_spring_config(content, kind, path))
        if not result.inventory_items and not result.entities:
            result.merge(_extract_generic_text_resources(content, path))
        return result.deduplicate()

    if kind in ("config", "text", "documentation", "log"):
        result = ExtractionResult()
        if "*SERVERS" in content or "*SERVICES" in content or "*DM_LOCAL_SERVICES" in content:
            result.merge(import_tuxedo_config(content, path))
        result.merge(import_explain_plan(content, path))
        result.merge(_extract_generic_text_resources(content, path))
        return result.deduplicate()

    return ExtractionResult()


def extract(content: str, kind: str, path: str):
    """Compatibility wrapper returning (entities_3tuples, edges_4tuples)."""
    rich = extract_rich(content, kind, path)
    entities = list({(e.name, e.kind, e.source_path) for e in rich.entities})
    edges = list({(e.source, e.relation, e.target, e.source_path) for e in rich.edges})
    return entities, edges
