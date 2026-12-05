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
