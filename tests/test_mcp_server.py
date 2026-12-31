"""Tests for `truequery mcp`: stdio JSON-RPC 2.0 server, tools, safety,
`--print-config`, and Part 3 wording updates.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from truequery import __version__, cli, mcp_server

REPO = Path(__file__).resolve().parent.parent
SHOP = REPO / "examples" / "shop"
SRC = str(REPO / "plugin" / "engine" / "src")


def _sub_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONUTF8"] = "1"
    return env


def _spawn_mcp(root: Path | str, frames: list[bytes], timeout: float = 30.0):
    """Run `python -m truequery.cli mcp --root <root>` over real stdio."""
    proc = subprocess.run(
        [sys.executable, "-I", "-c",
         f"import sys; sys.path.insert(0, {SRC!r}); "
         "from truequery.cli import main; sys.exit(main())",
         "mcp", "--root", str(root)],
        input=b"".join(frames),
        capture_output=True,
        timeout=timeout,
    )
    return proc


def _frame(obj: dict | list) -> bytes:
    return (json.dumps(obj) + "\n").encode("utf-8")


def _parse_frames(raw_stdout: bytes) -> list[dict]:
    assert b"\r\n" not in raw_stdout, f"CRLF found on stdout: {raw_stdout!r}"
    lines = [line for line in raw_stdout.split(b"\n") if line]
    return [json.loads(line.decode("utf-8")) for line in lines]


def _init_msg(req_id=1, version="2025-11-25") -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }


def _initialized_notif() -> dict:
    return {"jsonrpc": "2.0", "method": "notifications/initialized"}


# ---------------------------------------------------------------------------
# Protocol versions, lifecycle, framing, and edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", mcp_server.HANDSHAKE_VERSIONS)
def test_handshake_supported_versions_subprocess(version):
    proc = _spawn_mcp(
        SHOP,
        [
            _frame(_init_msg(1, version)),
            _frame(_initialized_notif()),
            _frame({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            _frame({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
        ],
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    frames = _parse_frames(proc.stdout)
    assert len(frames) == 3  # notification produces no frame
    init_res = frames[0]["result"]
    assert init_res["protocolVersion"] == version
    assert init_res["capabilities"] == {"tools": {}}
    assert init_res["serverInfo"] == {"name": "truequery", "version": __version__}
    assert frames[1]["result"] == {}
    tools = frames[2]["result"]["tools"]
    assert len(tools) == 9
    for tool in tools:
        if version in mcp_server.ANNOTATIONS_VERSIONS:
            # a database is outside the project: open world
            assert tool["annotations"] == {
                "readOnlyHint": True,
                "openWorldHint": tool["name"] in mcp_server._DATABASE_TOOLS,
                "idempotentHint": True,
            }
        else:
            assert "annotations" not in tool


def test_unsupported_version_in_handshake_returns_latest_supported():
    srv = mcp_server.MCPServer(root=str(SHOP))
    resp = srv.handle_message(_init_msg(1, "1999-01-01"))
    assert resp["result"]["protocolVersion"] == mcp_server.HANDSHAKE_VERSIONS[0]


def test_stateless_2026_07_28_discover_and_call_without_initialize():
    proc = _spawn_mcp(
        SHOP,
        [
            _frame({
                "jsonrpc": "2.0",
                "id": "disc-1",
                "method": "server/discover",
                "params": {
                    "_meta": {
                        mcp_server.META_PROTOCOL_KEY: "2026-07-28",
                    }
                },
            }),
            _frame({
                "jsonrpc": "2.0",
                "id": "list-1",
                "method": "tools/list",
                "params": {
                    "_meta": {
                        mcp_server.META_PROTOCOL_KEY: "2026-07-28",
                    }
                },
            }),
            _frame({
                "jsonrpc": "2.0",
                "id": "call-1",
                "method": "tools/call",
                "params": {
                    "_meta": {
                        mcp_server.META_PROTOCOL_KEY: "2026-07-28",
                    },
                    "name": "truequery_rules",
                    "arguments": {"slug": "sql/not-in-nullable-subquery"},
                },
            }),
        ],
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    frames = _parse_frames(proc.stdout)
    assert len(frames) == 3
    disc = frames[0]["result"]
    assert disc["resultType"] == "complete"
    assert "2026-07-28" in disc["supportedVersions"]
    assert disc["capabilities"] == {"tools": {}}
    assert disc["_meta"][mcp_server.META_SERVER_INFO_KEY] == {
        "name": "truequery",
        "version": __version__,
    }
    assert len(frames[1]["result"]["tools"]) == 9
    call_res = frames[2]["result"]
    assert call_res["isError"] is False
    assert "sql/not-in-nullable-subquery" in call_res["content"][0]["text"]


def test_unsupported_meta_protocol_version_returns_32022():
    srv = mcp_server.MCPServer(root=str(SHOP))
    resp = srv.handle_message({
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/list",
        "params": {"_meta": {mcp_server.META_PROTOCOL_KEY: "2099-01-01"}},
    })
    assert resp["error"]["code"] == mcp_server.ERR_UNSUPPORTED_VERSION
    assert resp["error"]["data"]["requested"] == "2099-01-01"
    assert "2026-07-28" in resp["error"]["data"]["supported"]
    assert "2025-11-25" in resp["error"]["data"]["supported"]


def test_tools_list_schemas_and_descriptions():
    srv = mcp_server.MCPServer(root=str(SHOP))
    srv.handle_message(_init_msg(1, "2025-11-25"))
    resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = {t["name"]: t for t in resp["result"]["tools"]}
    assert set(tools) == {
        "truequery_context",
        "truequery_detect",
        "truequery_review",
        "truequery_rules",
        "truequery_verify",
        "truequery_verify_query",
        "truequery_verify_schema",
        "truequery_verify_reconcile",
        "truequery_facts",
    }
    assert "allow_result" not in tools["truequery_verify_query"]["inputSchema"][
        "properties"]
    for name, tool in tools.items():
        desc = tool["description"]
        assert len(desc) <= 400, f"{name} description too long ({len(desc)})"
        assert not re.search(r"\btq\b", desc), f"{name} uses tq alias"
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
    assert tools["truequery_detect"]["inputSchema"]["required"] == ["paths"]
    assert tools["truequery_detect"]["inputSchema"]["properties"]["paths"]["minItems"] == 1


def test_five_tools_on_demo_shop():
    proc = _spawn_mcp(
        SHOP,
        [
            _frame(_init_msg(1)),
            _frame(_initialized_notif()),
            _frame({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "truequery_context", "arguments": {}},
            }),
            _frame({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {
                    "name": "truequery_detect",
                    "arguments": {"paths": ["dbt_repo/models/marts/fct_orders.sql"]},
                },
            }),
            _frame({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "truequery_review", "arguments": {"data": False}},
            }),
            _frame({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "truequery_rules", "arguments": {"all": True}},
            }),
            _frame({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "truequery_verify", "arguments": {}},
            }),
        ],
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    frames = _parse_frames(proc.stdout)
    assert len(frames) == 6
    ctx = frames[1]["result"]
    assert ctx["isError"] is False
    assert str(SHOP.resolve()) in ctx["content"][0]["text"]
    assert "DATA.md" in ctx["content"][0]["text"] or "stack=" in ctx["content"][0]["text"]

    det = frames[2]["result"]
    assert det["isError"] is False
    assert "no findings" in det["content"][0]["text"]

    rev = frames[3]["result"]
    assert rev["isError"] is False
    assert "TrueQuery receipt" in rev["content"][0]["text"]
    assert "no problems" not in rev["content"][0]["text"]

    rul = frames[4]["result"]
    assert rul["isError"] is False
    assert "sql/not-in-nullable-subquery" in rul["content"][0]["text"]

    ver = frames[5]["result"]
    assert ver["isError"] is False
    assert "TrueQuery" in ver["content"][0]["text"] or "dataset" in ver["content"][0]["text"]


def test_findings_are_not_tool_errors(tmp_path):
    (tmp_path / "bad.sql").write_text("DELETE FROM orders;\n", encoding="utf-8")
    srv = mcp_server.MCPServer(root=str(tmp_path))
    srv.handle_message(_init_msg(1))
    resp = srv.handle_message({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "truequery_detect", "arguments": {"paths": ["bad.sql"]}},
    })
    res = resp["result"]
    assert res["isError"] is False
    text = res["content"][0]["text"]
    assert text.startswith("findings reported")
    assert "sql/unguarded-update-delete" in text


def test_errors_unknown_method_unknown_tool_bad_args(tmp_path):
    (tmp_path / "q.sql").write_text("SELECT 1;\n", encoding="utf-8")
    srv = mcp_server.MCPServer(root=str(tmp_path))
    srv.handle_message(_init_msg(1))

    # Unknown method -> -32601
    r = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
    assert r["error"]["code"] == mcp_server.ERR_METHOD_NOT_FOUND

    # Unknown tool -> isError True
    r = srv.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "truequery_init", "arguments": {}},
    })
    assert r["result"]["isError"] is True
    assert "unknown tool" in r["result"]["content"][0]["text"]

    # Unknown argument -> refused
    r = srv.handle_message({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "truequery_context", "arguments": {"bogus": 1}},
    })
    assert r["result"]["isError"] is True
    assert "unknown argument" in r["result"]["content"][0]["text"]

    # Wrong argument types -> refused
    for tool, args in [
        ("truequery_detect", {"paths": "q.sql"}),
        ("truequery_detect", {"paths": []}),
        ("truequery_review", {"data": "yes"}),
        ("truequery_rules", {"all": "true"}),
        ("truequery_rules", {"slug": "set"}),
        ("truequery_verify", {"datasets": "orders"}),
    ]:
        r = srv.handle_message({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        })
        assert r["result"]["isError"] is True, (tool, args, r)


def test_path_outside_root_dotdot_symlink_and_dash(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "secret.sql"
    outside.write_text("DELETE FROM users;\n", encoding="utf-8")
    (root / "ok.sql").write_text("SELECT 1;\n", encoding="utf-8")
    link = root / "escape.sql"
    link.symlink_to(outside)

    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message(_init_msg(1))

    for bad_path in ["../secret.sql", str(outside), "escape.sql"]:
        r = srv.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "truequery_detect", "arguments": {"paths": [bad_path]}},
        })
        assert r["result"]["isError"] is True
        text = r["result"]["content"][0]["text"]
        assert "outside the server root" in text
        assert str(root.resolve()) in text

    # Path starting with '-' is refused
    for flag_like in ["--json", "-v", "-q.sql"]:
        r = srv.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "truequery_detect", "arguments": {"paths": [flag_like]}},
        })
        assert r["result"]["isError"] is True
        assert "must not start with '-'" in r["result"]["content"][0]["text"]


def test_parse_errors_batches_notifications_utf8_and_crlf():
    srv = mcp_server.MCPServer(root=str(SHOP))
    in_buf = io.BytesIO(
        b"{not json\n"
        b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]\n'
        b"\xff\xfe\xfd\n"
        b'{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":1}}\r\n'
        b'{"jsonrpc":"2.0","id":"str-1","method":"ping"}\r\n'
        b'{"jsonrpc":"2.0","id":0,"method":"ping"}\r\n'
    )
    out_buf = io.BytesIO()
    rc = srv.serve(stdin=in_buf, stdout=out_buf)
    assert rc == 0
    frames = _parse_frames(out_buf.getvalue())
    assert len(frames) == 5  # notification produced no frame
    assert frames[0]["id"] is None and frames[0]["error"]["code"] == mcp_server.ERR_PARSE
    assert frames[1]["id"] is None and frames[1]["error"]["code"] == mcp_server.ERR_INVALID_REQUEST
    assert frames[2]["id"] is None and frames[2]["error"]["code"] == mcp_server.ERR_PARSE
    assert frames[3] == {"jsonrpc": "2.0", "id": "str-1", "result": {}}
    assert frames[4] == {"jsonrpc": "2.0", "id": 0, "result": {}}


def test_printing_tool_cannot_corrupt_stdout():
    err_buf = io.StringIO()
    srv = mcp_server.MCPServer(root=str(SHOP), stderr=err_buf)

    def noisy_runner(argv, root):
        print("STRAY PRINT TO STDOUT")
        return 0, "tool output", ""

    srv._runner = noisy_runner
    in_buf = io.BytesIO(
        _frame(_init_msg(1))
        + _frame({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "truequery_rules", "arguments": {}},
        })
    )
    out_buf = io.BytesIO()
    assert srv.serve(stdin=in_buf, stdout=out_buf) == 0
    frames = _parse_frames(out_buf.getvalue())
    assert len(frames) == 2
    assert frames[1]["result"]["isError"] is False
    assert "STRAY PRINT TO STDOUT" in err_buf.getvalue()
    assert b"STRAY PRINT TO STDOUT" not in out_buf.getvalue()


def test_crashing_tool_caught_and_server_continues():
    err_buf = io.StringIO()
    srv = mcp_server.MCPServer(root=str(SHOP), stderr=err_buf)

    def crashing_runner(argv, root):
        raise RuntimeError("boom inside tool")

    srv._runner = crashing_runner
    in_buf = io.BytesIO(
        _frame(_init_msg(1))
        + _frame({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "truequery_rules", "arguments": {}},
        })
        + _frame({"jsonrpc": "2.0", "id": 3, "method": "ping"})
    )
    out_buf = io.BytesIO()
    assert srv.serve(stdin=in_buf, stdout=out_buf) == 0
    frames = _parse_frames(out_buf.getvalue())
    assert len(frames) == 3
    crash = frames[1]["result"]
    assert crash["isError"] is True
    msg = crash["content"][0]["text"]
    assert "\n" not in msg
    # The class stays; words the messages never use go (they may be data).
    assert msg.startswith("internal error running truequery_rules: RuntimeError: ")
    assert "boom" not in msg and msg.endswith("(details written to stderr)")
    assert "Traceback" not in msg
    assert "Traceback" in err_buf.getvalue()
    assert frames[2] == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_output_capping():
    srv = mcp_server.MCPServer(root=str(SHOP), max_output_chars=200)
    srv._runner = lambda argv, root: (0, "x" * 1000, "")
    srv.handle_message(_init_msg(1))
    resp = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_rules", "arguments": {}},
    })
    text = resp["result"]["content"][0]["text"]
    assert "Output capped at 200 characters" in text
    assert "pass a `slug` to see one rule" in text


def test_oversized_request_line_rejected_and_server_recovers():
    srv = mcp_server.MCPServer(root=str(SHOP), max_line_bytes=1024)
    big = b'{"jsonrpc":"2.0","id":1,"method":"ping","pad":"' + b"a" * 5000 + b'"}\n'
    in_buf = io.BytesIO(big + _frame({"jsonrpc": "2.0", "id": 2, "method": "ping"}))
    out_buf = io.BytesIO()
    assert srv.serve(stdin=in_buf, stdout=out_buf) == 0
    frames = _parse_frames(out_buf.getvalue())
    assert len(frames) == 2
    assert frames[0]["id"] is None
    assert frames[0]["error"]["code"] == mcp_server.ERR_INVALID_REQUEST
    assert "exceeds maximum size" in frames[0]["error"]["message"]
    assert frames[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_call_before_initialize_and_double_initialize():
    srv = mcp_server.MCPServer(root=str(SHOP))
    early = srv.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "truequery_rules", "arguments": {}},
    })
    assert early["error"]["code"] == mcp_server.ERR_NOT_INITIALIZED == -32600

    first = srv.handle_message(_init_msg(2, "2025-03-26"))
    second = srv.handle_message(_init_msg(3, "2025-11-25"))
    assert first["result"]["protocolVersion"] == "2025-03-26"
    assert second["result"]["protocolVersion"] == "2025-11-25"


def test_symlinked_root_file_root_and_empty_root(tmp_path, capsys):
    real_dir = tmp_path / "real_proj"
    real_dir.mkdir()
    (real_dir / "q.sql").write_text("SELECT 1;\n", encoding="utf-8")
    sym_dir = tmp_path / "sym_proj"
    sym_dir.symlink_to(real_dir)

    srv = mcp_server.MCPServer(root=str(sym_dir))
    assert srv.root == str(real_dir.resolve())
    srv.handle_message(_init_msg(1))
    resp = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_detect", "arguments": {"paths": ["q.sql"]}},
    })
    assert resp["result"]["isError"] is False

    # Root that is a file -> CLI returns exit 2
    f = tmp_path / "not_a_dir.sql"
    f.write_text("SELECT 1;\n", encoding="utf-8")
    code = cli.main(["mcp", "--root", str(f)])
    captured = capsys.readouterr()
    assert code == 2
    assert "must be a directory" in captured.err

    # Root with no project files -> clear note pointing to --root
    empty = tmp_path / "empty"
    empty.mkdir()
    srv_empty = mcp_server.MCPServer(root=str(empty))
    srv_empty.handle_message(_init_msg(1))
    r = srv_empty.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_context", "arguments": {}},
    })
    text = r["result"]["content"][0]["text"]
    assert str(empty.resolve()) in text
    assert "no project files" in text
    assert "--root" in text


# ---------------------------------------------------------------------------
# --print-config
# ---------------------------------------------------------------------------


def _extract_json_blocks(text: str) -> list[dict]:
    """Extract every top-level `{...}` JSON object from `--print-config` output."""
    blocks = []
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        start = text.find("{", idx)
        if start == -1:
            break
        obj, end = decoder.raw_decode(text, start)
        blocks.append(obj)
        idx = end
    return blocks


@pytest.mark.parametrize("client", mcp_server.CLIENTS)
def test_print_config_all_clients_valid_pinned_and_readonly(tmp_path, monkeypatch, capsys, client):
    monkeypatch.chdir(tmp_path)
    before = sorted(p.name for p in tmp_path.iterdir())
    code = cli.main(["mcp", "--print-config", client])
    captured = capsys.readouterr()
    after = sorted(p.name for p in tmp_path.iterdir())
    assert code == 0, captured.err
    assert before == after == []  # never writes any file
    out = captured.out
    assert f"truequery=={__version__}" in out
    assert mcp_server.CLIENT_DOCS[client]["url"] in out

    if client == "codex":
        parsed = tomllib.loads(out)
        entry = parsed["mcp_servers"]["truequery"]
        assert entry["command"] == "uvx"
        assert f"truequery=={__version__}" in entry["args"]
        assert "mcp" in entry["args"]
    else:
        blocks = _extract_json_blocks(out)
        # uvx form + pip form (+ Cursor's user-file block, VS Code's old format)
        assert len(blocks) == (3 if client in ("cursor", "vscode") else 2)
        top_key = "mcpServers"
        uvx_cfg = blocks[0][top_key]["truequery"]
        pip_cfg = blocks[1][top_key]["truequery"]
        assert uvx_cfg["command"] == "uvx"
        assert f"truequery=={__version__}" in uvx_cfg["args"]
        assert pip_cfg["command"] == "truequery"
        assert "mcp" in pip_cfg["args"]
        if client == "cursor":
            assert "${workspaceFolder}" in uvx_cfg["args"]
            assert uvx_cfg["type"] == "stdio"
            assert "--root" not in blocks[2]["mcpServers"]["truequery"]["args"]
        if client == "vscode":
            assert uvx_cfg["type"] == "stdio"
            assert "--root" not in uvx_cfg["args"]
            assert "~/.copilot/mcp-config.json" in out
            assert "deprecated" in out
            old = blocks[2]["servers"]["truequery"]
            assert "${workspaceFolder}" in old["args"]
        if client == "claude":
            assert f"claude mcp add --transport stdio truequery -- uvx --from truequery=={__version__} truequery mcp" in out


def test_print_config_gemini_alias_matches_antigravity(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    code_ag = cli.main(["mcp", "--print-config", "antigravity"])
    out_ag = capsys.readouterr().out
    code_gm = cli.main(["mcp", "--print-config", "gemini"])
    out_gm = capsys.readouterr().out
    assert code_ag == 0 and code_gm == 0
    assert list(tmp_path.iterdir()) == []
    assert "alias" in out_gm.lower()
    assert "antigravity" in out_gm.lower()
    assert out_ag in out_gm
    assert _extract_json_blocks(out_gm) == _extract_json_blocks(out_ag)


def test_print_config_unknown_client_refused(capsys):
    code = cli.main(["mcp", "--print-config", "unknown-ide"])
    captured = capsys.readouterr()
    assert code == 2
    for known in mcp_server.CLIENTS:
        assert known in captured.err


# ---------------------------------------------------------------------------
# Part 3: wording checks (no "clean:" / "no problems")
# ---------------------------------------------------------------------------


def test_wording_no_clean_or_no_problems(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ok.sql").write_text("SELECT id FROM orders ORDER BY id;\n", encoding="utf-8")
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\ngrain: one row per order\nkeys: [id]\n",
        encoding="utf-8",
    )

    assert cli.main(["detect", "ok.sql"]) == 0
    det_out = capsys.readouterr().out
    assert det_out.strip() == "no findings in 1 file checked offline"
    assert "clean:" not in det_out

    assert cli.main(["review", "ok.sql"]) == 0
    rev_out = capsys.readouterr().out
    assert "no findings in 1 file checked offline" in rev_out
    assert "Found        no findings by the checks that ran" in rev_out
    assert "no problems" not in rev_out
    assert "clean:" not in rev_out

    assert cli.main(["contract", "validate"]) == 0
    val_out = capsys.readouterr().out
    assert val_out.strip() == "no errors in 1 contract validated"
    assert "clean:" not in val_out


# ---------------------------------------------------------------------------
# Fix round: honest verify status & walked symlink jail
# ---------------------------------------------------------------------------


def _make_sqlite_project(root: Path, tables: list[str]) -> None:
    import sqlite3

    (root / "models").mkdir(exist_ok=True)
    (root / "models" / "q.sql").write_text("SELECT id FROM orders;\n", encoding="utf-8")
    (root / "contracts").mkdir(exist_ok=True)
    db_path = root / "local.db"
    conn = sqlite3.connect(db_path)
    try:
        for table in tables:
            conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
            conn.execute(f"INSERT INTO {table} (id) VALUES (1), (2)")
        conn.commit()
    finally:
        conn.close()
    for table in tables:
        (root / "contracts" / f"{table}.yaml").write_text(
            f"version: 2\n"
            f"dataset: {table}\n"
            f"grain: one row per {table}\n"
            f"keys: [id]\n"
            f"location:\n"
            f"  database: local.db\n"
            f"  relation: {table}\n",
            encoding="utf-8",
        )


def test_verify_and_review_data_no_false_verified_without_contracts(tmp_path):
    (tmp_path / "only.sql").write_text("SELECT id FROM orders;\n", encoding="utf-8")
    srv = mcp_server.MCPServer(root=str(tmp_path))
    srv.handle_message(_init_msg(1))

    # truequery_verify on a SQL-only folder must not say "verified"
    ver = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_verify", "arguments": {}},
    })["result"]
    assert ver["isError"] is False
    ver_first = ver["content"][0]["text"].splitlines()[0]
    assert ver_first == "nothing verified: no contract points at local data"

    # truequery_review with data=true on the same folder must also say nothing verified
    rev = srv.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "truequery_review", "arguments": {"data": True}},
    })["result"]
    assert rev["isError"] is False
    rev_first = rev["content"][0]["text"].splitlines()[0]
    assert "nothing verified: no contract points at local data" in rev_first
    assert not rev_first.lower().startswith("verified")


def test_verify_and_review_data_report_verified_count_when_datasets_read(tmp_path):
    p1 = tmp_path / "one"
    p1.mkdir()
    _make_sqlite_project(p1, ["orders"])
    srv1 = mcp_server.MCPServer(root=str(p1))
    srv1.handle_message(_init_msg(1))

    ver1 = srv1.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_verify", "arguments": {}},
    })["result"]
    assert ver1["isError"] is False
    assert ver1["content"][0]["text"].splitlines()[0] == "verified: 1 dataset matches its contract"

    rev1 = srv1.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "truequery_review", "arguments": {"data": True}},
    })["result"]
    assert rev1["isError"] is False
    assert (
        rev1["content"][0]["text"].splitlines()[0]
        == "no findings by the checks that ran; verified: 1 dataset matches its contract"
    )

    p2 = tmp_path / "two"
    p2.mkdir()
    _make_sqlite_project(p2, ["orders", "customers"])
    srv2 = mcp_server.MCPServer(root=str(p2))
    srv2.handle_message(_init_msg(1))

    ver2 = srv2.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_verify", "arguments": {}},
    })["result"]
    assert ver2["isError"] is False
    assert ver2["content"][0]["text"].splitlines()[0] == "verified: 2 datasets match their contracts"


def test_walked_symlinks_outside_root_skipped_and_listed_as_not_checked(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret_sql = outside / "secret.sql"
    secret_sql.write_text(
        "SELECT id FROM secret_marker_table WHERE id NOT IN (SELECT x FROM secret_sub_table);\n",
        encoding="utf-8",
    )
    secret_py = outside / "secret.py"
    secret_py.write_text(
        "import pandas as pd\ndf = pd.DataFrame({'a': [1]})\ndf.groupby('a').first()\n",
        encoding="utf-8",
    )

    proj = tmp_path / "proj"
    models = proj / "models"
    models.mkdir(parents=True)
    (models / "ok.sql").write_text("SELECT id FROM local_orders;\n", encoding="utf-8")
    (models / "link-out.sql").symlink_to(secret_sql)
    (models / "link-out.py").symlink_to(secret_py)

    srv = mcp_server.MCPServer(root=str(proj))
    srv.handle_message(_init_msg(1))

    # 1. truequery_review with no paths
    rev = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_review", "arguments": {}},
    })["result"]
    assert rev["isError"] is False
    rev_text = rev["content"][0]["text"]
    assert "secret_marker_table" not in rev_text
    assert "secret_sub_table" not in rev_text
    assert "local_orders" in rev_text
    assert "outside the project root" in rev_text
    assert "models/link-out.sql" in rev_text
    assert "models/link-out.py" in rev_text
    assert rev_text.splitlines()[0] == "not everything could be checked: see Not checked below"

    # 2. truequery_detect with ["."]
    det = srv.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "truequery_detect", "arguments": {"paths": ["."]}},
    })["result"]
    assert det["isError"] is False
    det_text = det["content"][0]["text"]
    assert "secret_marker_table" not in det_text
    assert "not-in-nullable-subquery" not in det_text
    assert "pandas-groupby-first" not in det_text
    assert "outside the project root" in det_text
    assert "models/link-out.sql" in det_text
    assert det_text.splitlines()[0] == "not everything could be checked: see Not checked below"

    # 3. truequery_context with folder target and with no target
    for req_id, arguments in ((4, {"target": "models"}), (5, {})):
        ctx = srv.handle_message({
            "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
            "params": {"name": "truequery_context", "arguments": arguments},
        })["result"]
        assert ctx["isError"] is False
        ctx_text = ctx["content"][0]["text"]
        assert "secret_marker_table" not in ctx_text
        assert "outside the project root" in ctx_text
        assert "models/link-out.sql" in ctx_text


def test_mcp_output_speaks_mcp_for_rules_context_and_review(tmp_path):
    # 1. truequery_rules: says `all: true` (never `--all`) and includes legend
    (tmp_path / "q.sql").write_text("SELECT id FROM orders;\n", encoding="utf-8")
    srv = mcp_server.MCPServer(root=str(tmp_path))
    srv.handle_message(_init_msg(1))

    rules_res = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_rules", "arguments": {}},
    })["result"]
    assert rules_res["isError"] is False
    rules_text = rules_res["content"][0]["text"]
    assert "use --all" not in rules_text
    assert "pass all: true" in rules_text
    assert "Legend:" in rules_text
    assert "immediate =" in rules_text
    assert "stop =" in rules_text

    # 2. truequery_context with no target, no DATA.md, no contracts:
    #    no raw CONTEXT_STALE, no "(target references no tables)", explicit init hint
    ctx_res = srv.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "truequery_context", "arguments": {}},
    })["result"]
    assert ctx_res["isError"] is False
    ctx_text = ctx_res["content"][0]["text"]
    assert "CONTEXT_STALE" not in ctx_text
    assert "(target references no tables)" not in ctx_text
    assert "no target passed" in ctx_text
    assert "No DATA.md and no contracts found" in ctx_text
    assert "truequery init" in ctx_text

    # 3. truequery_review with local SQLite contract (data=false):
    #    receipt hint names truequery_review / data: true instead of CLI `--data`
    proj_db = tmp_path / "with_db"
    proj_db.mkdir()
    _make_sqlite_project(proj_db, ["orders"])
    srv_db = mcp_server.MCPServer(root=str(proj_db))
    srv_db.handle_message(_init_msg(1))

    rev_res = srv_db.handle_message({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "truequery_review", "arguments": {}},
    })["result"]
    assert rev_res["isError"] is False
    rev_text = rev_res["content"][0]["text"]
    assert "truequery review --data" not in rev_text
    assert "data: true" in rev_text

    ctx_db = srv_db.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "truequery_context", "arguments": {}},
    })["result"]
    assert ctx_db["isError"] is False
    ctx_db_text = ctx_db["content"][0]["text"]
    assert "truequery verify " not in ctx_db_text
    assert "truequery_verify" in ctx_db_text
    assert "No DATA.md found" in ctx_db_text
    assert "1 contract loaded" in ctx_db_text
