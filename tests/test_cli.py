import json

from app.cli import main as cli_main
from app.config import settings


def test_cli_index_all_roots_and_queries(tmp_path, monkeypatch, capsys):
    root_c = tmp_path / "c_repo"
    root_sql = tmp_path / "sql_repo"
    root_c.mkdir()
    root_sql.mkdir()

    (root_c / "calc.c").write_text(
        "int compute_fee(int x) { return x * 2; }\n"
        "int run_cycle(int x) { return compute_fee(x); }\n",
        encoding="utf-8",
    )
    (root_sql / "schema.sql").write_text(
        "CREATE TABLE BILLING_CYCLE (ID NUMBER);\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "workspace_roots", f"{root_c};{root_sql}")
    monkeypatch.setattr(settings, "database_path", str(tmp_path / "cli.sqlite3"))

    # Index all roots
    assert cli_main(["index", "--all"]) == 0
    idx_out = json.loads(capsys.readouterr().out)
    assert idx_out["indexed"] == 2
    assert len(idx_out["roots_indexed"]) == 2
    assert idx_out["resolution"]["calls_resolved"] == 1

    # Stats
    assert cli_main(["stats"]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["documents"] == 2
    assert st_out["edge_confidence"]["resolved"] == 1

    # Search
    assert cli_main(["search", "BILLING_CYCLE"]) == 0
    s_out = json.loads(capsys.readouterr().out)
    assert len(s_out["results"]) == 1
    assert s_out["results"][0]["path"].endswith("schema.sql")

    # Call graph
    assert cli_main(["call-graph", "compute_fee", "--direction", "callers"]) == 0
    cg_out = json.loads(capsys.readouterr().out)
    assert any(e["source"] == "run_cycle" and e["target"] == "compute_fee" for e in cg_out["edges"])

    # Invalid path returns non-zero exit code cleanly
    assert cli_main(["index", "../escape"]) == 1
