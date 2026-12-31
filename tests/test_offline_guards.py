"""Offline house-rule guards (import-time and call-time).

TrueQuery's checker, hooks, and stdio MCP server must never import remote
database drivers or touch the network. Later tracks that add remote adapters
keep them strictly behind explicit database commands (`verify` / `init --from-db`)
and leave these tests passing untouched.

Excluded from the import ban (and guarded at call time instead):
- ``socket`` and ``urllib.parse`` are imported transitively by Python's stdlib
  (``logging``, ``pathlib``) and ``sqlglot`` for URL/URI parsing only; they do
  not open network connections on import. Network-client modules
  (``urllib.request``, ``http.client``, ``ssl``) remain banned at import time.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from truequery import cli, hook, verify as V

REPO = Path(__file__).resolve().parent.parent
SHOP = REPO / "examples" / "shop"
SRC = str(REPO / "plugin" / "engine" / "src")

BANNED_IMPORT_PREFIXES = (
    "psycopg",
    "psycopg2",
    "pymysql",
    "google.cloud",
    "snowflake",
    "truequery.adapters",
    "truequery.facts",
    "truequery.factstool",
    "truequery.measure",
    "truequery.measurelinks",
    "truequery.measuresql",
    "duckdb",
    "urllib.request",
    "http.client",
    "ssl",
)


def _block_sockets(monkeypatch) -> None:
    def _deny(*args, **kwargs):
        raise AssertionError(
            f"offline violation: attempted network call with args={args!r}"
        )

    monkeypatch.setattr(socket, "socket", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)


def test_import_guard_fresh_subprocess():
    code = f"""
import sys
sys.path.insert(0, {SRC!r})
import truequery.cli
import truequery.engine
import truequery.hook
import truequery.mcp_server
import truequery.analyzers.sql
import truequery.analyzers.pandas_checks
import truequery.analyzers.pandas_contracts
import truequery.analyzers.project_checks

banned = {BANNED_IMPORT_PREFIXES!r}
hits = sorted(
    m for m in sys.modules
    if any(m == prefix or m.startswith(prefix + ".") for prefix in banned)
)
print(hits)
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "[]", f"forbidden modules imported: {proc.stdout}"


def test_call_guard_cli_offline_on_demo_shop_and_fixture(tmp_path, monkeypatch, capsys):
    _block_sockets(monkeypatch)

    # Demo shop
    monkeypatch.chdir(SHOP)
    assert cli.main(["detect", "dbt_repo/models/marts/fct_orders.sql"]) in (0, 1)
    capsys.readouterr()
    assert cli.main(["review"]) in (0, 1)
    capsys.readouterr()
    assert cli.main(["context"]) == 0
    capsys.readouterr()
    assert cli.main(["rules"]) == 0
    capsys.readouterr()

    # Fixture project
    proj = tmp_path / "fixture"
    proj.mkdir()
    (proj / "q.sql").write_text("SELECT id FROM orders WHERE id NOT IN (SELECT x FROM bad);\n",
                                encoding="utf-8")
    monkeypatch.chdir(proj)
    assert cli.main(["detect", "q.sql"]) == 1
    capsys.readouterr()
    assert cli.main(["review", "q.sql"]) == 1
    capsys.readouterr()
    assert cli.main(["context", "--target", "q.sql"]) == 0
    capsys.readouterr()
    assert cli.main(["rules", "sql/not-in-nullable-subquery"]) == 0
    capsys.readouterr()


@pytest.mark.parametrize("harness", ["claude", "muse"])
def test_call_guard_hooks_offline(tmp_path, monkeypatch, capsys, harness):
    _block_sockets(monkeypatch)
    proj = tmp_path / f"hook_{harness}"
    proj.mkdir()
    target = proj / "q.sql"
    target.write_text("SELECT id FROM orders WHERE x = NULL;\n", encoding="utf-8")
    monkeypatch.chdir(proj)

    if harness == "claude":
        post_payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Write",
            "cwd": str(proj),
            "session_id": "offline-test",
            "tool_input": {"file_path": str(target)},
        }
    else:
        post_payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "write_file",
            "cwd": str(proj),
            "session_id": "offline-test",
            "tool_input": {"path": str(target)},
        }
    stop_payload = {
        "hook_event_name": "Stop",
        "cwd": str(proj),
        "session_id": "offline-test",
    }

    class _Args:
        def __init__(self, h):
            self.harness = h
            self.event = "auto"
            self.log_file = None

    monkeypatch.setattr(hook, "read_stdin", lambda timeout=5.0: json.dumps(post_payload))
    assert hook.main(_Args(harness)) == 0
    capsys.readouterr()

    monkeypatch.setattr(hook, "read_stdin", lambda timeout=5.0: json.dumps(stop_payload))
    assert hook.main(_Args(harness)) == 0
    capsys.readouterr()


def test_hooks_never_load_the_facts_store(tmp_path, isolated_home):
    """Facts about the project's own database are in the cache, the hook
    checks a query on that database that needs no table's key, and never
    loads the store, nor the code that measures. The one load the hook may
    make: `truequery.facts`, read only, when a join's table has no key from
    a contract, the database or a dbt test
    (tests/test_w3_4_measured_keys.py, which also bans `truequery.measure*`
    there)."""
    import sqlite3
    from truequery import facts
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nconnections:\n"
        "  shop: {kind: sqlite, path: shop.sqlite}\n```\n", encoding="utf-8")
    con = sqlite3.connect(proj / "shop.sqlite")
    con.execute("CREATE TABLE orders (id INTEGER, status TEXT)")
    con.commit()
    con.close()
    (proj / "q.sql").write_text("SELECT status FROM orders WHERE id = 1\n",
                                encoding="utf-8")
    target = facts.resolve(str(proj), "shop",
                           {"shop": {"kind": "sqlite", "path": "shop.sqlite"}})
    facts.Store(target.id).set_meta(kind="sqlite", database="main", values=True)
    for event, tool in (("SessionStart", {}), ("PostToolUse", {
            "tool_name": "Write", "tool_input": {"file_path": str(proj / "q.sql")}}),
            ("Stop", {})):
        payload = {"hook_event_name": event, "cwd": str(proj),
                   "session_id": "facts-guard", **tool}
        code = f"""
import sys
sys.path.insert(0, {SRC!r})
from truequery.cli import main
main(["hook", "--harness", "claude"])
print(sorted(m for m in sys.modules
             if m in ("truequery.facts", "truequery.measure")), file=sys.stderr)
"""
        proc = subprocess.run([sys.executable, "-c", code], cwd=proj, timeout=60,
                              input=json.dumps(payload), capture_output=True,
                              text=True)
        assert proc.stderr.strip().endswith("[]"), (event, proc.stderr)


def test_call_guard_mcp_subprocess_all_tools(tmp_path):
    """Run every MCP tool over a real stdio subprocess with sockets blocked."""
    proj = tmp_path / "mcp_offline"
    proj.mkdir()
    (proj / "q.sql").write_text("SELECT id FROM orders ORDER BY id;\n", encoding="utf-8")
    (proj / "data.csv").write_text("id,status\n1,paid\n2,refunded\n", encoding="utf-8")
    (proj / "contracts").mkdir()
    (proj / "contracts" / "orders.yaml").write_text(
        "version: 2\n"
        "dataset: orders\n"
        "kind: files\n"
        "location:\n"
        "  path: data.csv\n"
        "  format: csv\n"
        "grain: one row per order\n"
        "keys: [id]\n"
        "columns:\n"
        "  id: {type: string, nullable: false}\n"
        "  status: {type: string, values: [paid, refunded]}\n",
        encoding="utf-8",
    )

    duckdb_ready = V.duckdb_status()["installed"]
    requests = [
        {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                       "clientInfo": {"name": "offline-guard", "version": "1"}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "truequery_context", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "truequery_detect", "arguments": {"paths": ["q.sql"]}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "truequery_review", "arguments": {"paths": ["q.sql"]}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
         "params": {"name": "truequery_rules", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
         "params": {"name": "truequery_facts",
                    "arguments": {"question": "search", "text": "orders"}}},
    ]
    if duckdb_ready:
        requests.append({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "truequery_verify", "arguments": {}},
        })

    wrapper = f"""
import socket, sys
def _deny(*a, **kw):
    raise RuntimeError("offline violation in MCP subprocess")
socket.socket = _deny
socket.create_connection = _deny
socket.getaddrinfo = _deny
sys.path.insert(0, {SRC!r})
from truequery.cli import main
sys.exit(main(["mcp", "--root", {str(proj)!r}]))
"""
    payload = b"".join((json.dumps(r) + "\n").encode("utf-8") for r in requests)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", wrapper],
        input=payload,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    frames = [json.loads(line.decode("utf-8"))
              for line in proc.stdout.split(b"\n") if line]
    expected_count = 7 if duckdb_ready else 6
    assert len(frames) == expected_count
    # No facts here: an answer, not a crash (tests/test_facts_tool.py asks
    # the questions with sockets and SQLite blocked).
    facts = frames.pop(5)["result"]
    assert facts["isError"] and "DATA.md declares none" in facts["content"][0]["text"]
    for frame in frames[1:]:
        assert frame["result"]["isError"] is False, frame
    if duckdb_ready:
        assert "verified: 1 dataset matches its contract" in frames[-1]["result"]["content"][0]["text"]
