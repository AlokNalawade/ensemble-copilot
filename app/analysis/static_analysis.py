"""Read-only local static analysis adapter (clang-tidy) for approved C files."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.db import connect
from app.security import resolve_approved_path

_DIAG_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?P<col>\d+):\s*(?P<severity>warning|error|note):\s*(?P<message>.+?)(?:\s+\[(?P<check>[^\]]+)\])?$"
)


def parse_clang_tidy_output(output: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for line in output.splitlines():
        m = _DIAG_RE.match(line.strip())
        if not m:
            continue
        findings.append(
            {
                "file": m.group("file"),
                "line": int(m.group("line")),
                "column": int(m.group("col")),
                "severity": m.group("severity"),
                "message": m.group("message"),
                "check": m.group("check") or "",
            }
        )
    return findings


def _find_compile_db_dir(file_path: Path) -> Path | None:
    resolved = str(file_path.resolve()).replace("\\", "/").lower()
    with connect() as c:
        row = c.execute(
            "SELECT compile_db_path FROM compile_units "
            "WHERE lower(replace(file_path, '\\', '/')) = ?",
            (resolved,),
        ).fetchone()
    if row and row["compile_db_path"]:
        p = Path(row["compile_db_path"]).parent
        if p.exists():
            return p
    return None


def run_clang_tidy(
    relative_path: str,
    checks: str = "bugprone-*,clang-analyzer-*,cert-*,misc-*",
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Run read-only clang-tidy against an approved local C source file if installed."""
    target = resolve_approved_path(relative_path)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(relative_path)
    if target.suffix.lower() not in (".c", ".h"):
        raise ValueError("Static analysis only supports approved .c or .h files.")

    binary = shutil.which("clang-tidy")
    if not binary:
        return {
            "tool": "clang-tidy",
            "available": False,
            "file": str(target),
            "findings": [],
            "message": "clang-tidy is not installed on PATH. Install LLVM/Clang locally to enable static analysis.",
        }

    # Strict read-only invocation: never pass --fix or modify source files.
    safe_checks = re.sub(r"[^A-Za-z0-9_*,.-]", "", checks) or "bugprone-*,clang-analyzer-*"
    cmd: list[str] = [binary, f"--checks=-*,{safe_checks}", str(target)]

    compile_db_dir = _find_compile_db_dir(target)
    if compile_db_dir is not None:
        cmd.extend(["-p", str(compile_db_dir)])
    else:
        cmd.append("--")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(5, min(timeout_seconds, 60)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "tool": "clang-tidy",
            "available": True,
            "file": str(target),
            "findings": [],
            "error": "clang-tidy timed out.",
        }

    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    findings = parse_clang_tidy_output(combined)
    return {
        "tool": "clang-tidy",
        "available": True,
        "read_only": True,
        "file": str(target),
        "compile_db_used": str(compile_db_dir) if compile_db_dir else None,
        "exit_code": proc.returncode,
        "findings": findings,
    }
