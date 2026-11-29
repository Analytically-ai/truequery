"""`truequery mcp`, fix round 3: one test per finding of the focused
re-review of `b521b1e` (findings 1-4, the five nits, and the thread guard
from its "Unsure" recommendation 3).
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

from truequery import cli, engine as E, mcp_server
from truequery import project as P
from truequery.analyzers import project_checks as PC

REPO = Path(__file__).resolve().parent.parent
WARN_SQL = "SELECT w.name, COUNT(*) FROM widgets w GROUP BY w.ref;\n"
SQLITE_DATA_MD = "# data\n\n```tq-config\ndialect: sqlite\n```\n"
IGNORE_Q = json.dumps({"ignores": [
    {"rule": "sql/group-by-bare-column", "path": "models/q.sql",
     "reason": "planted"}]})
INCREMENTAL_SQL = ("{{ config(materialized='incremental') }}\n"
                   "select 1 as id\n")
UNIQUE_KEY_YML = ("version: 2\nmodels:\n  - name: m\n"
                  "    config:\n      unique_key: id\n")

needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks need extra rights on Windows")


def _w(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _server(root) -> mcp_server.MCPServer:
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {}}})
    return srv


def _call(srv, name, arguments) -> dict:
    return srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })["result"]


def _text(res: dict) -> str:
    return res["content"][0]["text"]


def _first(res: dict) -> str:
    return _text(res).splitlines()[0]


# --- Finding 1 (read side): ignores from outside the root are not used ----


def test_ignores_inside_the_root_still_hide_the_finding(tmp_path):
    _w(tmp_path / "DATA.md", SQLITE_DATA_MD)
    _w(tmp_path / "models" / "q.sql", WARN_SQL)
    _w(tmp_path / ".truequery" / "ignores.json", IGNORE_Q)
    text = _text(_call(_server(tmp_path), "truequery_review", {}))
    assert "1 hidden by ignores" in text
    assert "outside the project root" not in text


@needs_symlinks
@pytest.mark.parametrize("link", ["folder", "file"])
def test_ignores_linked_out_of_the_root_are_not_used(tmp_path, link):
    out = tmp_path / "out"
    _w(out / "ignores.json", IGNORE_Q)
    proj = tmp_path / "proj"
    _w(proj / "DATA.md", SQLITE_DATA_MD)
    _w(proj / "models" / "q.sql", WARN_SQL)
    if link == "folder":
        (proj / ".truequery").symlink_to(out)
    else:
        (proj / ".truequery").mkdir()
        (proj / ".truequery" / "ignores.json").symlink_to(out / "ignores.json")
    res = _call(_server(proj), "truequery_review", {})
    text = _text(res)
    assert _first(res).startswith("findings reported")
    assert "sql/group-by-bare-column" in text
    assert "hidden by ignores" not in text
    assert "outside the project root: .truequery/ignores.json" in text


@needs_symlinks
def test_cli_still_reads_ignores_through_a_link(tmp_path, capsys):
    # The jail is MCP-only: the CLI's behaviour is unchanged.
    out = tmp_path / "out"
    _w(out / "ignores.json", IGNORE_Q)
    proj = tmp_path / "proj"
    _w(proj / "models" / "q.sql", WARN_SQL)
    (proj / ".truequery").symlink_to(out)
    assert len(E.load_ignores(str(proj))) == 1


# --- Finding 2: dbt YAML next to a model, linked out of the root ----------


def _dbt_project(proj: Path) -> None:
    _w(proj / "dbt_project.yml", "name: p\nversion: '1'\nprofile: p\n")
    _w(proj / "models" / "m.sql", INCREMENTAL_SQL)


def test_unique_key_yaml_inside_the_root_still_counts(tmp_path):
    _dbt_project(tmp_path)
    _w(tmp_path / "models" / "m.yml", UNIQUE_KEY_YML)
    text = _text(_call(_server(tmp_path), "truequery_review", {}))
    assert "model/unique-key-merge-key" not in text


@needs_symlinks
def test_unique_key_yaml_linked_out_is_not_read(tmp_path, monkeypatch):
    out = tmp_path / "out"
    _w(out / "m.yml", UNIQUE_KEY_YML)
    proj = tmp_path / "proj"
    _dbt_project(proj)
    (proj / "models" / "m.yml").symlink_to(out / "m.yml")

    opened: list[str] = []
    real_open = open

    def spy_open(path, *args, **kwargs):
        opened.append(os.path.realpath(str(path)))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy_open)
    res = _call(_server(proj), "truequery_review", {})
    monkeypatch.undo()
    text = _text(res)
    assert "[error] model/unique-key-merge-key" in text
    assert "models/m.yml" in text and "outside the project root" in text
    assert os.path.realpath(str(out / "m.yml")) not in opened
    # The original still reads it outside the jail (the CLI is unchanged).
    assert PC._yaml_unique_key(str(proj / "models" / "m.sql")) is True


def test_yaml_unique_key_keep_filter_is_asked_first(tmp_path):
    _w(tmp_path / "m.yml", UNIQUE_KEY_YML)
    asked: list[str] = []
    model = str(tmp_path / "m.sql")
    assert PC._yaml_unique_key(model, keep=lambda p: asked.append(p) or False) is False
    assert asked == [str(tmp_path / "m.yml")]


# --- Finding 3: exit 1 says when not everything was checked ---------------


def test_findings_plus_unparsed_file_say_not_everything(tmp_path):
    _w(tmp_path / "DATA.md", SQLITE_DATA_MD)
    _w(tmp_path / "models" / "q.sql", WARN_SQL)
    _w(tmp_path / "models" / "zz_broken.sql", "SELECT FROM WHERE ((;\n")
    first = _first(_call(_server(tmp_path), "truequery_review", {}))
    assert first == ("findings reported: review the details below; not "
                     "everything could be checked: see Not checked below")


def test_findings_alone_have_no_not_everything_tail(tmp_path):
    _w(tmp_path / "DATA.md", SQLITE_DATA_MD)
    _w(tmp_path / "models" / "q.sql", WARN_SQL)
    first = _first(_call(_server(tmp_path), "truequery_detect", {"paths": ["models"]}))
    assert first == "findings reported: review the details below"


@needs_symlinks
def test_findings_plus_outside_skip_say_not_everything(tmp_path):
    out = tmp_path / "out"
    _w(out / "x.sql", "SELECT 1;\n")
    proj = tmp_path / "proj"
    _w(proj / "DATA.md", SQLITE_DATA_MD)
    _w(proj / "models" / "q.sql", WARN_SQL)
    (proj / "models" / "x.sql").symlink_to(out / "x.sql")
    first = _first(_call(_server(proj), "truequery_review", {}))
    assert first.startswith("findings reported")
    assert first.endswith("; not everything could be checked: see Not checked below")


def test_status_line_exit_1_reads_unverified_from_stats():
    line, err = mcp_server._status_line(
        "truequery_review", 1, "/r", "", stats={"files": 2, "findings": 1,
                                                "unverified": True})
    assert err is False
    assert line.endswith("not everything could be checked: see Not checked below")


# --- Finding 4: docs name declared bases as a deliberate outside read ----


def test_docs_name_declared_bases_as_an_outside_read():
    doc = (REPO / "docs" / "mcp.md").read_text(encoding="utf-8")
    assert "Three things outside the root are read on purpose" in doc
    assert "(`bases:`)" in doc
    assert "`.truequery/ignores.json`, when it or the `.truequery` folder links out" in doc


# --- Nits -----------------------------------------------------------------


def test_python_file_without_sql_says_no_sql_found(tmp_path):
    _w(tmp_path / "a.py", "import os; print(os.getcwd())\n")
    first = _first(_call(_server(tmp_path), "truequery_review", {}))
    assert first == ("nothing checked: no SQL found (in .sql files or inside "
                     "Python) under the project root")


@pytest.mark.parametrize("bad_id, says_null", [(1.5, False), (None, True),
                                               ([1], False)])
def test_bad_id_message_names_null_only_for_null(tmp_path, bad_id, says_null):
    srv = mcp_server.MCPServer(root=str(tmp_path))
    resp = srv.handle_message({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
    assert resp["error"]["code"] == -32600
    assert ("null" in resp["error"]["message"]) is says_null


def test_missing_claude_project_dir_is_named(tmp_path, monkeypatch, capsys):
    missing = str(tmp_path / "nonexistent")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", missing)
    assert cli.main(["mcp"]) == 2
    err = capsys.readouterr().err
    assert f"CLAUDE_PROJECT_DIR (no --root given) does not exist: {missing}" in err
    assert cli.main(["mcp", "--root", missing]) == 2
    assert f"--root does not exist: {missing}" in capsys.readouterr().err


@needs_symlinks
def test_context_says_no_usable_data_md_when_it_links_out(tmp_path):
    out = tmp_path / "out"
    _w(out / "DATA.md", SQLITE_DATA_MD)
    proj = tmp_path / "proj"
    _w(proj / "q.sql", "SELECT 1;\n")
    _w(proj / "contracts" / "w.yaml",
       "version: 2\ndataset: widgets\ngrain: one row per ref\n"
       "keys: [ref]\ncolumns:\n  ref: {type: string}\n")
    (proj / "DATA.md").symlink_to(out / "DATA.md")
    ctx = _text(_call(_server(proj), "truequery_context", {}))
    assert "No usable DATA.md (it links out of the project root" in ctx
    assert "1 contract loaded" in ctx


@needs_symlinks
def test_context_stack_ignores_dbt_project_linked_out(tmp_path):
    out = tmp_path / "out"
    _w(out / "dbt_project.yml", "name: p\nprofile: p\n")
    proj = tmp_path / "proj"
    _w(proj / "models" / "q.sql", "SELECT 1;\n")
    (proj / "dbt_project.yml").symlink_to(out / "dbt_project.yml")
    ctx = _text(_call(_server(proj), "truequery_context", {}))
    assert "stack=dbt" not in ctx
    assert "stack=plain" in ctx
    assert "outside the project root: dbt_project.yml" in ctx
    # Outside the jail, the CLI's stack detection is unchanged.
    assert P.detect_stack(str(proj)) == "dbt"


@needs_symlinks
def test_profiles_yml_linked_out_is_not_read(tmp_path):
    out = tmp_path / "out"
    _w(out / "profiles.yml",
       "p:\n  target: dev\n  outputs:\n    dev: {type: postgres}\n")
    proj = tmp_path / "proj"
    _w(proj / "dbt_project.yml", "name: p\nprofile: p\n")
    _w(proj / "models" / "q.sql", "SELECT 1;\n")
    (proj / "profiles.yml").symlink_to(out / "profiles.yml")
    with mcp_server._jail(str(proj.resolve())) as (skipped, _):
        assert P._read_yaml_file(str(proj / "profiles.yml")) is None
        # A file named outside the root on purpose is still read.
        assert P._read_yaml_file(str(out / "profiles.yml")) is not None
    assert skipped == {"profiles.yml"}


# --- "Unsure" 3: the jail refuses a second thread -------------------------


def test_jail_refuses_another_thread_and_allows_nesting(tmp_path):
    root = str(tmp_path.resolve())
    entered, release = threading.Event(), threading.Event()
    errors: list[BaseException] = []

    def holder():
        try:
            with mcp_server._jail(root):
                with mcp_server._jail(root):  # nesting in one thread is fine
                    entered.set()
                    release.wait(10)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
            entered.set()

    thread = threading.Thread(target=holder)
    thread.start()
    assert entered.wait(10)
    saved = E.load_ignores
    with pytest.raises(RuntimeError, match="another thread"):
        with mcp_server._jail(root):
            pass  # pragma: no cover
    assert E.load_ignores is saved  # the refused entry patched nothing
    release.set()
    thread.join(10)
    assert not errors
    assert mcp_server._JAIL_STATE == {"thread": None, "depth": 0}
    with mcp_server._jail(root):  # free again once the holder is done
        pass
    assert mcp_server._JAIL_STATE == {"thread": None, "depth": 0}
