"""With no `dialect` in DATA.md, the static checks parse with the kind of
the database DATA.md declares. Before, a project that declared only a
SQLite database parsed its SQL with no dialect, so a backtick-quoted
name (`Low Grade`) made the file "could not parse (not checked)"."""

from __future__ import annotations

import io
import json

import pytest

from truequery import cli, hook
from truequery import project as P

# Backticks quote a name in SQLite (and MySQL), not in the default dialect.
BACKTICKS = "SELECT s.`Low Grade` FROM schools s WHERE s.`High Grade` = '12';\n"


def _data_md(root, body: str) -> None:
    (root / "DATA.md").write_text(f"# shop\n\n```tq-config\n{body}```\n",
                                  "utf-8")


@pytest.mark.parametrize("config,want", [
    ({"dialect": "postgres",
      "connections": {"a": {"kind": "sqlite"}}, "default_connection": "a"},
     "postgres"),                                   # set explicitly: wins
    ({"connections": {"a": {"kind": "sqlite"}, "b": {"kind": "postgres"}},
      "default_connection": "b"}, "postgres"),      # the default's kind
    ({"connections": {"a": {"kind": "duckdb"}}}, "duckdb"),  # the one kind
    ({"connections": {"a": {"kind": "sqlite"}, "b": {"kind": "sqlite"}}},
     "sqlite"),                                     # one kind, shared
    ({"connections": {"a": {"kind": "sqlite"}, "b": {"kind": "duckdb"}}},
     None),                                         # mixed, no default
    ({"connections": {}}, None),
    ({}, None),
    (None, None),
    ({"dialect": None, "connections": "not a mapping"}, None),
])
def test_dialect_for(config, want):
    assert P.dialect_for(config) == want


def _detect(root, monkeypatch, capsys, *argv) -> str:
    monkeypatch.chdir(root)
    capsys.readouterr()
    cli.main(["detect", *argv, "q.sql"])
    return capsys.readouterr().out


def test_detect_parses_with_the_connection_kind(tmp_path, monkeypatch, capsys):
    (tmp_path / "q.sql").write_text(BACKTICKS, "utf-8")
    _data_md(tmp_path, "connections:\n  s: {kind: sqlite, path: s.sqlite}\n")
    out = _detect(tmp_path, monkeypatch, capsys)
    assert "could not parse" not in out
    assert "1 file checked" in out


def test_without_a_connection_nothing_changes(tmp_path, monkeypatch, capsys):
    (tmp_path / "q.sql").write_text(BACKTICKS, "utf-8")
    _data_md(tmp_path, "stack: plain\n")
    assert "could not parse" in _detect(tmp_path, monkeypatch, capsys)


def test_explicit_dialect_and_flag_still_win(tmp_path, monkeypatch, capsys):
    (tmp_path / "q.sql").write_text(BACKTICKS, "utf-8")
    _data_md(tmp_path, "dialect: postgres\nconnections:\n"
                       "  s: {kind: sqlite, path: s.sqlite}\n")
    # Postgres doesn't read backticks: the explicit dialect is used.
    assert "could not parse" in _detect(tmp_path, monkeypatch, capsys)
    _data_md(tmp_path, "connections:\n  s: {kind: sqlite, path: s.sqlite}\n")
    assert "could not parse" in _detect(tmp_path, monkeypatch, capsys,
                                        "--dialect", "postgres")


def test_context_names_the_dialect(tmp_path, monkeypatch, capsys):
    _data_md(tmp_path, "connections:\n  s: {kind: duckdb, path: s.duckdb}\n")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    cli.main(["context"])
    assert "dialect=duckdb" in capsys.readouterr().out


class _Args:
    def __init__(self):
        self.harness, self.event, self.log_file, self.scope = (
            "claude", "auto", None, "project")


def test_stop_hook_checks_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("TRUEQUERY_PLUGIN_VERSION", raising=False)
    _data_md(tmp_path, "connections:\n  s: {kind: sqlite, path: s.sqlite}\n")
    (tmp_path / "q.sql").write_text(BACKTICKS, "utf-8")

    def event(payload):
        payload = {"cwd": str(tmp_path), "session_id": "s1", **payload}
        monkeypatch.setattr(hook, "read_stdin",
                            lambda timeout=5.0: json.dumps(payload))
        out = io.StringIO()
        monkeypatch.setattr(hook.sys, "stdout", out)
        hook.main(_Args())
        return out.getvalue()

    event({"hook_event_name": "PostToolUse", "tool_name": "Write",
           "tool_input": {"file_path": str(tmp_path / "q.sql")}})
    text = event({"hook_event_name": "Stop"})
    assert "could not parse" not in text
    assert "UNVERIFIED" not in text


# -- findings follow the engine; a Python driver import comes first ---------
DIVISION = 'cur = None\ncur.execute("SELECT 1/2 AS r, a FROM orders")\n'
BARE = ("SELECT o.`customer_id`, o.name, SUM(o.amount) FROM orders o "
        "GROUP BY o.`customer_id`;\n")
DUCK = "connections:\n  s: {kind: duckdb, path: s.duckdb}\n"
LITE = "connections:\n  s: {kind: sqlite, path: s.sqlite}\n"


def _detect_files(root, monkeypatch, capsys, *files) -> str:
    monkeypatch.chdir(root)
    capsys.readouterr()
    cli.main(["detect", *files])
    return capsys.readouterr().out


def test_python_import_beats_the_declared_database(tmp_path, monkeypatch,
                                                   capsys):
    _data_md(tmp_path, DUCK)
    (tmp_path / "pg.py").write_text("import psycopg2\n" + DIVISION, "utf-8")
    (tmp_path / "plain.py").write_text(DIVISION, "utf-8")
    out = _detect_files(tmp_path, monkeypatch, capsys, "pg.py", "plain.py")
    # psycopg2 says Postgres, where 1/2 truncates; with no import, the
    # declared DuckDB database decides, and DuckDB's / doesn't truncate.
    assert "pg.py:3" in out and "sql/integer-division-truncation" in out
    assert "plain.py" not in out


def test_python_without_import_follows_the_declared_database(
        tmp_path, monkeypatch, capsys):
    _data_md(tmp_path, LITE)
    (tmp_path / "plain.py").write_text(DIVISION, "utf-8")
    out = _detect_files(tmp_path, monkeypatch, capsys, "plain.py")
    assert "plain.py:2" in out and "sql/integer-division-truncation" in out


def test_sqlite_finding_and_ignore_round_trip(tmp_path, monkeypatch, capsys):
    _data_md(tmp_path, LITE)
    (tmp_path / "q.sql").write_text(BARE, "utf-8")
    out = _detect_files(tmp_path, monkeypatch, capsys, "q.sql")
    assert "sql/group-by-bare-column" in out
    capsys.readouterr()
    assert cli.main(["ignore", "add", "sql/group-by-bare-column", "q.sql:1",
                     "--reason", "test"]) == 0
    out = _detect_files(tmp_path, monkeypatch, capsys, "q.sql")
    assert "1 hidden by ignores" in out


def test_review_lists_tables_read_with_the_declared_dialect(
        tmp_path, monkeypatch, capsys):
    _data_md(tmp_path, LITE)
    (tmp_path / "q.sql").write_text(BACKTICKS, "utf-8")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    cli.main(["review", "q.sql"])
    out = capsys.readouterr().out
    assert "No contract  schools" in out
    assert "could not parse" not in out


def test_git_baseline_uses_the_same_dialect(tmp_path, monkeypatch):
    import shutil
    import subprocess
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    from truequery import engine as E
    _data_md(tmp_path, LITE)
    (tmp_path / "q.sql").write_text(BARE, "utf-8")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t",
           "-c", "user.email=t@example.com"]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "base"], check=True)
    (tmp_path / "q.sql").write_text(BARE + "SELECT 1;\n", "utf-8")
    cfg = P.load_config(str(tmp_path))
    results = E.run([str(tmp_path / "q.sql")], str(tmp_path), config=cfg)
    hook.attribute_findings(str(tmp_path), results, None,
                            P.connection_dialect(cfg))
    found = [f for r in results for f in r.findings
             if f.rule == "sql/group-by-bare-column"]
    assert found and found[0]._attribution == "existing"


def test_context_with_a_postgres_connection(tmp_path, monkeypatch, capsys):
    _data_md(tmp_path, "connections:\n  pg: {kind: postgres, dsn_env: PG}\n")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    cli.main(["context"])
    assert "dialect=postgres" in capsys.readouterr().out


def test_connection_dialect_ignores_the_explicit_one():
    cfg = {"dialect": "bigquery", "connections": {"a": {"kind": "sqlite"}}}
    assert P.connection_dialect(cfg) == "sqlite"
    assert P.dialect_for(cfg) == "bigquery"


# -- a Python file whose driver differs from the declared database ----------
MYSQL_PY = ('import pymysql\ncur = None\n'
            'cur.execute("""SELECT o.cid, o.name, SUM(o.amount) # c\n'
            'FROM orders o GROUP BY o.cid""")\n')


def test_python_ignore_hash_matches_detect(tmp_path, monkeypatch, capsys):
    """`#` starts a comment in MySQL only: the statement hash depends on
    the dialect, so ignore add must use the import as detect does."""
    _data_md(tmp_path, DUCK)
    (tmp_path / "my.py").write_text(MYSQL_PY, "utf-8")
    out = _detect_files(tmp_path, monkeypatch, capsys, "my.py")
    assert "sql/group-by-bare-column" in out
    capsys.readouterr()
    assert cli.main(["ignore", "add", "sql/group-by-bare-column", "my.py:3",
                     "--reason", "test"]) == 0
    assert "1 hidden by ignores" in _detect_files(tmp_path, monkeypatch,
                                                   capsys, "my.py")


def test_python_git_baseline_with_a_declared_database(tmp_path, monkeypatch):
    import shutil
    import subprocess
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    from truequery import engine as E
    _data_md(tmp_path, DUCK)
    (tmp_path / "my.py").write_text(MYSQL_PY, "utf-8")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t",
           "-c", "user.email=t@example.com"]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "base"], check=True)
    (tmp_path / "my.py").write_text(MYSQL_PY + "x = 1\n", "utf-8")
    cfg = P.load_config(str(tmp_path))
    results = E.run([str(tmp_path / "my.py")], str(tmp_path), config=cfg)
    hook.attribute_findings(str(tmp_path), results, None,
                            P.connection_dialect(cfg))
    found = [f for r in results for f in r.findings
             if f.rule == "sql/group-by-bare-column"]
    assert found and found[0]._attribution == "existing"


def test_review_tables_use_the_python_files_driver(tmp_path, monkeypatch,
                                                   capsys):
    """`~` is Postgres regex matching; SQLite can't parse it, so the
    table list must parse the file's SQL as Postgres, as the checks do."""
    _data_md(tmp_path, LITE)
    (tmp_path / "pg.py").write_text(
        'import psycopg2\ncur = None\n'
        'cur.execute("SELECT a FROM orders WHERE x ~ \'a\'")\n', "utf-8")
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    cli.main(["review", "pg.py"])
    assert "No contract  orders" in capsys.readouterr().out
