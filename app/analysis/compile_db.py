"""Ingestion and flag parsing for Clang/CMake compile_commands.json."""
from __future__ import annotations

import json
import shlex
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.db import connect


@dataclass
class CompileUnitInfo:
    file_path: str
    directory: str
    compiler: str = ""
    c_standard: str = ""
    include_dirs: list[str] = field(default_factory=list)
    defines: dict[str, str] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    command: str = ""
    compile_db_path: str = ""


def _split_command(command: str) -> list[str]:
    # Handle Windows backslashes without breaking POSIX quotes.
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _resolve_relative(base_dir: str, raw_path: str) -> str:
    p = Path(raw_path)
    if p.is_absolute():
        return str(p)
    if base_dir:
        return str((Path(base_dir) / p))
    return raw_path


def parse_compile_flags(
    tokens: list[str],
    directory: str = "",
) -> tuple[str, str, list[str], dict[str, str], list[str]]:
    """Extract (compiler, c_standard, include_dirs, defines, flags) from compiler argv."""
    if not tokens:
        return "", "", [], {}, []

    compiler = tokens[0]
    c_standard = ""
    include_dirs: list[str] = []
    defines: dict[str, str] = {}
    flags: list[str] = []

    i = 1
    while i < len(tokens):
        tok = tokens[i]

        # Standard flag: -std=c99, -std=gnu11, /std:c11, -ansi
        if tok.startswith("-std="):
            c_standard = tok.split("=", 1)[1].strip()
            flags.append(tok)
        elif tok.startswith("/std:"):
            c_standard = tok.split(":", 1)[1].strip()
            flags.append(tok)
        elif tok == "-ansi":
            c_standard = c_standard or "c89"
            flags.append(tok)

        # Include directories: -I dir, -Idir, -isystem dir, -iquote dir, /Idir
        elif tok in ("-I", "-isystem", "-iquote", "/I"):
            if i + 1 < len(tokens):
                inc = _resolve_relative(directory, tokens[i + 1])
                include_dirs.append(inc)
                flags.extend([tok, tokens[i + 1]])
                i += 1
        elif tok.startswith("-I") and len(tok) > 2:
            include_dirs.append(_resolve_relative(directory, tok[2:]))
            flags.append(tok)
        elif tok.startswith("-isystem") and len(tok) > 8:
            include_dirs.append(_resolve_relative(directory, tok[8:]))
            flags.append(tok)
        elif tok.startswith("/I") and len(tok) > 2:
            include_dirs.append(_resolve_relative(directory, tok[2:]))
            flags.append(tok)

        # Macro definitions: -DFOO, -DFOO=1, -D FOO=1, /DFOO=1, -UFOO
        elif tok in ("-D", "/D"):
            if i + 1 < len(tokens):
                kv = tokens[i + 1]
                key, _, val = kv.partition("=")
                defines[key] = val if "=" in kv else "1"
                flags.extend([tok, kv])
                i += 1
        elif (tok.startswith("-D") or tok.startswith("/D")) and len(tok) > 2:
            kv = tok[2:]
            key, _, val = kv.partition("=")
            defines[key] = val if "=" in kv else "1"
            flags.append(tok)
        elif tok == "-U" and i + 1 < len(tokens):
            defines.pop(tokens[i + 1], None)
            flags.extend([tok, tokens[i + 1]])
            i += 1
        elif tok.startswith("-U") and len(tok) > 2:
            defines.pop(tok[2:], None)
            flags.append(tok)

        # Skip -o <output> filename from flags list
        elif tok == "-o" and i + 1 < len(tokens):
            i += 1

        # Keep remaining compiler flags (-W*, -O*, -f*, -m*, -g*, -pthread, etc.)
        elif tok.startswith("-") or tok.startswith("/"):
            flags.append(tok)

        i += 1

    # Deduplicate include dirs while preserving search order
    seen_inc: set[str] = set()
    ordered_inc: list[str] = []
    for d in include_dirs:
        if d not in seen_inc:
            seen_inc.add(d)
            ordered_inc.append(d)

    return compiler, c_standard, ordered_inc, defines, flags


def parse_compile_commands(content: str, compile_db_path: str) -> list[CompileUnitInfo]:
    """Parse JSON contents of a compile_commands.json file."""
    data = json.loads(content)
    if not isinstance(data, list):
        raise ValueError("compile_commands.json must contain a JSON array of command objects.")

    units: list[CompileUnitInfo] = []
    db_dir = str(Path(compile_db_path).parent)
    for entry in data:
        if not isinstance(entry, dict):
            continue
        raw_file = str(entry.get("file", "")).strip()
        directory = str(entry.get("directory", "")).strip() or db_dir
        if not raw_file:
            continue

        file_path_obj = Path(raw_file)
        if not file_path_obj.is_absolute() and directory:
            file_path_obj = Path(directory) / file_path_obj
        try:
            normalized_file = str(file_path_obj.resolve())
        except OSError:
            normalized_file = str(file_path_obj)

        raw_args = entry.get("arguments")
        raw_cmd = entry.get("command")
        if isinstance(raw_args, list) and raw_args:
            tokens = [str(a) for a in raw_args]
            cmd_str = " ".join(tokens)
        elif isinstance(raw_cmd, str) and raw_cmd.strip():
            tokens = _split_command(raw_cmd)
            cmd_str = raw_cmd.strip()
        else:
            tokens = []
            cmd_str = ""

        compiler, c_standard, include_dirs, defines, flags = parse_compile_flags(tokens, directory=directory)
        units.append(
            CompileUnitInfo(
                file_path=normalized_file,
                directory=directory,
                compiler=compiler,
                c_standard=c_standard,
                include_dirs=include_dirs,
                defines=defines,
                flags=flags,
                command=cmd_str,
                compile_db_path=compile_db_path,
            )
        )
    return units


def store_compile_units(conn: sqlite3.Connection, units: list[CompileUnitInfo]) -> int:
    count = 0
    for u in units:
        conn.execute(
            """
            INSERT INTO compile_units(
                file_path, directory, compiler, c_standard,
                include_dirs, defines, flags, command, compile_db_path
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                directory=excluded.directory,
                compiler=excluded.compiler,
                c_standard=excluded.c_standard,
                include_dirs=excluded.include_dirs,
                defines=excluded.defines,
                flags=excluded.flags,
                command=excluded.command,
                compile_db_path=excluded.compile_db_path,
                indexed_at=CURRENT_TIMESTAMP
            """,
            (
                u.file_path,
                u.directory,
                u.compiler,
                u.c_standard,
                json.dumps(u.include_dirs),
                json.dumps(u.defines),
                json.dumps(u.flags),
                u.command,
                u.compile_db_path,
            ),
        )
        count += 1
    return count


def ingest_compile_db_file(path: Path, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    content = path.read_text(encoding="utf-8", errors="replace")
    resolved_db = str(path.resolve())
    units = parse_compile_commands(content, resolved_db)

    if conn is not None:
        stored = store_compile_units(conn, units)
    else:
        with connect() as c:
            stored = store_compile_units(c, units)

    standards = sorted({u.c_standard for u in units if u.c_standard})
    return {
        "compile_db": resolved_db,
        "units_ingested": stored,
        "standards": standards,
    }


def query_compile_units(file_query: str = "", limit: int = 20) -> list[dict[str, Any]]:
    term = file_query.strip()
    lim = max(1, min(int(limit), 100))
    with connect() as c:
        if term:
            rows = c.execute(
                "SELECT file_path, directory, compiler, c_standard, include_dirs, defines, flags, compile_db_path "
                "FROM compile_units WHERE file_path LIKE ? ORDER BY file_path LIMIT ?",
                (f"%{term}%", lim),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT file_path, directory, compiler, c_standard, include_dirs, defines, flags, compile_db_path "
                "FROM compile_units ORDER BY file_path LIMIT ?",
                (lim,),
            ).fetchall()

    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "file_path": r["file_path"],
                "directory": r["directory"],
                "compiler": r["compiler"],
                "c_standard": r["c_standard"] or "unspecified",
                "include_dirs": json.loads(r["include_dirs"] or "[]"),
                "defines": json.loads(r["defines"] or "{}"),
                "flags": json.loads(r["flags"] or "[]"),
                "compile_db_path": r["compile_db_path"],
            }
        )
    return out
