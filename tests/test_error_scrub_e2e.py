"""A cell value that makes a query fail never leaves the terminal's data
view: not through `verify --query` (text and `--json`), the MCP server's
`truequery_verify_query`, the receipt, the hook, evidence or any file
TrueQuery writes. DuckDB and SQLite, made to fail for real."""

from __future__ import annotations

import io
import json
import random
import sqlite3
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from truequery import cli, hook, mcp_server

duckdb = pytest.importorskip("duckdb")

DATA_MD = """# shop

```tq-config
version: 1
stack: plain
connections:
  duck: {{kind: duckdb, path: data/shop.duckdb}}
  lite: {{kind: sqlite, path: data/shop.sqlite}}
default_connection: {default}
```
"""

# A value with two quotes in it and a large number, on DuckDB and SQLite.
PLANTED_WORD = "PLANTEDWORDALICE"
PLANTED_NOTE = f"a' {PLANTED_WORD} 'b"
PLANTED_NUMBER = 987654321098

DUCK_QUERIES = ["SELECT CAST(note AS INTEGER) FROM users",
                "SELECT CAST(ssn_num AS SMALLINT) FROM users",
                "SELECT error(note) FROM users",
                "SELECT note::JSON FROM users",
                "SELECT CAST(note AS DATE) FROM users WHERE id = 1"]
LITE_QUERIES = ["SELECT json_extract('{}', note) FROM users"]


def make_project(root: Path, note: str, number: int, default: str) -> Path:
    (root / "data").mkdir(parents=True)
    con = duckdb.connect(str(root / "data" / "shop.duckdb"))
    con.execute("CREATE TABLE users (id INT, note VARCHAR, ssn_num BIGINT)")
    con.execute("INSERT INTO users VALUES (1, ?, ?)", [note, number])
    con.close()
    lite = sqlite3.connect(root / "data" / "shop.sqlite")
    lite.execute("CREATE TABLE users (id INT, note TEXT, ssn_num INT)")
    lite.execute("INSERT INTO users VALUES (1, ?, ?)", (note, number))
    lite.commit()
    lite.close()
    (root / "DATA.md").write_text(DATA_MD.format(default=default), "utf-8")
    return root


def run_cli(argv, monkeypatch, root):
    monkeypatch.chdir(root)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue() + err.getvalue()


def mcp_call(root, arguments):
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": "truequery_verify_query",
                                          "arguments": arguments}})
    return json.dumps(resp, ensure_ascii=False)


class _Args:
    harness, event, log_file, scope = "claude", "auto", None, "project"


def hook_event(root, monkeypatch, payload):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin", lambda timeout=5.0: json.dumps(payload))
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(_Args())
    monkeypatch.setattr(hook.sys, "stdout", hook.sys.__stdout__)
    return out.getvalue()


def written_files(*folders: Path) -> str:
    """Everything TrueQuery may have written: the project (but the databases
    themselves) and the test's home folder (user cache and config)."""
    text = []
    for folder in folders:
        for path in folder.rglob("*"):
            if path.is_file() and path.parent.name != "data":
                text.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(text)


def outputs(root, monkeypatch, queries, connection):
    """Every user-visible text for each failing query."""
    texts = []
    for n, sql in enumerate(queries):
        rel = f"q{n}.sql"
        (root / rel).write_text(sql + "\n", "utf-8")
        for argv in (["verify", "--query", rel, "--connection", connection],
                     ["verify", "--query", rel, "--connection", connection, "--json"],
                     ["verify", "--sql", sql, "--connection", connection, "--json"]):
            code, text = run_cli(argv, monkeypatch, root)
            assert code != 0, text
            texts.append(text)
        texts.append(mcp_call(root, {"path": rel, "connection": connection}))
        texts.append(mcp_call(root, {"sql": sql, "connection": connection}))
        # The hook: after the edit, and at the end of the turn.
        texts.append(hook_event(root, monkeypatch, {
            "hook_event_name": "PostToolUse", "tool_name": "Write",
            "tool_input": {"file_path": str(root / rel)}}))
    texts.append(hook_event(root, monkeypatch, {"hook_event_name": "Stop"}))
    for argv in (["review"], ["review", "--json"], ["review", "--data"]):
        texts.append(run_cli(argv, monkeypatch, root)[1])
    return texts


def test_cast_errors_over_mcp_and_cli(tmp_path, monkeypatch, isolated_home):
    root = make_project(tmp_path / "p", PLANTED_NOTE, PLANTED_NUMBER, "duck")
    (root / "q1.sql").write_text("SELECT CAST(note AS INTEGER) FROM users;\n", "utf-8")
    (root / "q2.sql").write_text("SELECT CAST(ssn_num AS SMALLINT) FROM users;\n", "utf-8")
    first = mcp_call(root, {"path": "q1.sql"})
    second = mcp_call(root, {"path": "q2.sql"})
    assert "the query couldn't run: ConversionException" in first
    assert "Could not convert string" in first and PLANTED_WORD not in first
    assert str(PLANTED_NUMBER) not in second
    assert "can't be cast because the value is out of range" in second
    texts = outputs(root, monkeypatch, DUCK_QUERIES, "duck")
    texts += outputs(root, monkeypatch, LITE_QUERIES, "lite")
    blob = "\n".join(texts) + written_files(root, isolated_home)
    assert PLANTED_WORD not in blob and str(PLANTED_NUMBER) not in blob


@pytest.mark.parametrize("seed", range(6))
def test_random_values_never_reach_any_output(tmp_path, monkeypatch, isolated_home,
                                              seed):
    rng = random.Random(seed)
    pieces = ["'", '"', "''", "\\", "\n", "`", "«", " ", "x", "é", "can't",
              "LINE 1:", "DETAIL:"]
    marker = "MK" + "".join(rng.choice("BCDFGHJKLMNPQRSTVWXZ") for _ in range(8))
    note = ("".join(rng.choice(pieces) for _ in range(rng.randint(0, 3))) + marker
            + "".join(rng.choice(pieces) for _ in range(rng.randint(0, 3))))
    number = rng.randint(10**10, 10**16)
    root = make_project(tmp_path / "p", note, number, rng.choice(["duck", "lite"]))
    texts = outputs(root, monkeypatch, DUCK_QUERIES, "duck")
    texts += outputs(root, monkeypatch, LITE_QUERIES, "lite")
    blob = "\n".join(texts) + written_files(root, isolated_home)
    assert marker not in blob, repr(note)
    assert str(number) not in blob
