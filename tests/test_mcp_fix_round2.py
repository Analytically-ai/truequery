"""`truequery mcp`, fix round 2: one test per item of the independent review
of `ec009f4` (blockers 1-3, items 4-8, nits 9-16) and the four polish items.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from truequery import cli, contract_v2, keylookup, mcp_server
from truequery import project as P

REPO = Path(__file__).resolve().parent.parent
SRC = str(REPO / "plugin" / "engine" / "src")
WARN_SQL = "SELECT w.name, COUNT(*) FROM widgets w GROUP BY w.ref;\n"
SQLITE_DATA_MD = "# data\n\n```tq-config\ndialect: sqlite\n```\n"
WIDGETS_CONTRACT = (
    "version: 2\ndataset: widgets\ngrain: one row per ref\n"
    "keys: [ref]\ncolumns:\n  ref: {type: string}\n"
)

needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks need extra rights on Windows")


def _w(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _init(req_id=1, version="2025-11-25") -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {}}}


def _server(root) -> mcp_server.MCPServer:
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message(_init())
    return srv


def _call(srv, name, arguments, req_id=2) -> dict:
    return srv.handle_message({
        "jsonrpc": "2.0", "id": req_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })["result"]


def _text(res: dict) -> str:
    return res["content"][0]["text"]


def _first(res: dict) -> str:
    return _text(res).splitlines()[0]


def _serve_bytes(srv, data: bytes) -> list[dict]:
    out = io.BytesIO()
    assert srv.serve(stdin=io.BytesIO(data), stdout=out) == 0
    raw = out.getvalue()
    raw.decode("ascii")  # frames are ASCII JSON
    return [json.loads(line) for line in raw.split(b"\n") if line]


_PING = b'{"jsonrpc":"2.0","id":99,"method":"ping"}\n'


# --- Blocker 1: the first line matches the body ---------------------------


def test_warning_only_result_says_findings_reported(tmp_path):
    _w(tmp_path / "DATA.md", SQLITE_DATA_MD)
    _w(tmp_path / "models" / "q.sql", WARN_SQL)
    srv = _server(tmp_path)
    for name, args in (("truequery_detect", {"paths": ["models"]}),
                       ("truequery_review", {})):
        res = _call(srv, name, args)
        assert res["isError"] is False
        assert "[warning] sql/group-by-bare-column" in _text(res)
        assert _first(res) == "findings reported: review the details below"


def test_detect_and_review_pass_fail_on_advisory(tmp_path):
    srv = mcp_server.MCPServer(root=str(tmp_path))
    det = srv._build_argv("truequery_detect", {"paths": ["."]})
    rev = srv._build_argv("truequery_review", {"data": True, "paths": ["."]})
    assert det[:3] == ["detect", "--fail-on", "advisory"]
    assert rev[:3] == ["review", "--fail-on", "advisory"]
    assert det.index("--") > det.index("advisory")


def test_nothing_checked_says_so(tmp_path):
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    _w(tmp_path / "docs" / "notes.md", "# notes\n")
    srv = _server(tmp_path)
    for name in ("truequery_detect", "truequery_review"):
        res = _call(srv, name, {"paths": ["docs"]})
        assert res["isError"] is False
        assert _first(res) == "nothing checked: no SQL found (in .sql files or inside Python) in those paths"
        assert "no findings" not in _first(res)


def test_nothing_checked_from_cli_text_when_runner_gives_no_counts():
    header, _ = mcp_server._status_line(
        "truequery_detect", 0, "/r", "truequery detect: no SQL files found\n",
        scope="in those paths")
    assert header.startswith("nothing checked")


# --- Blocker 2: one malformed frame never kills the server ----------------


# Whether json.loads hits its recursion limit on these depends on the
# Python build (3.14 on Linux and macOS parses them; Windows and older
# versions raise RecursionError). Either way the server must answer the
# frame properly and keep serving: a parse error when parsing fails, or
# exactly what the parsed message deserves when it succeeds.
@pytest.mark.parametrize("line,if_parsed", [
    (b"[" * 100_000 + b"]" * 100_000 + b"\n",
     {"id": None, "code": mcp_server.ERR_INVALID_REQUEST}),   # a batch
    (b'{"jsonrpc":"2.0","id":5,"method":"ping","params":'
     + b'{"a":' * 50_000 + b"1" + b"}" * 50_000 + b"}\n",
     {"id": 5, "result": {}}),                                  # a ping
], ids=["nested-brackets", "deep-params"])
def test_deep_json_is_answered_and_server_continues(line, if_parsed):
    frames = _serve_bytes(mcp_server.MCPServer(root=str(REPO)), line + _PING)
    first = frames[0]
    if first.get("error", {}).get("code") == mcp_server.ERR_PARSE:
        assert first["id"] is None
    elif "code" in if_parsed:
        assert first["id"] is if_parsed["id"]
        assert first["error"]["code"] == if_parsed["code"]
    else:
        assert first["id"] == if_parsed["id"]
        assert first["result"] == if_parsed["result"]
    assert frames[1] == {"jsonrpc": "2.0", "id": 99, "result": {}}


def test_lone_surrogate_in_method_is_answered(tmp_path):
    frames = _serve_bytes(
        mcp_server.MCPServer(root=str(tmp_path)),
        b'{"jsonrpc":"2.0","id":5,"method":"\\ud800"}\n' + _PING)
    assert frames[0]["id"] == 5
    assert frames[0]["error"]["code"] == mcp_server.ERR_METHOD_NOT_FOUND
    assert frames[1]["id"] == 99


def test_lone_surrogate_in_path_is_refused_and_server_continues(tmp_path):
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    frames = _serve_bytes(
        mcp_server.MCPServer(root=str(tmp_path)),
        json.dumps(_init()).encode() + b"\n"
        + b'{"jsonrpc":"2.0","id":6,"method":"tools/call","params":'
          b'{"name":"truequery_detect","arguments":{"paths":["\\ud800.sql"]}}}\n'
        + _PING)
    res = frames[1]["result"]
    assert res["isError"] is True
    assert "lone surrogate" in _text(res)
    assert frames[2]["id"] == 99


def test_any_exception_in_handling_gives_32603_with_the_id(tmp_path):
    class Broken(mcp_server.MCPServer):
        def handle_message(self, msg):
            raise KeyError("boom")

    err = io.StringIO()
    srv = Broken(root=str(tmp_path), stderr=err)
    frames = _serve_bytes(
        srv, b'{"jsonrpc":"2.0","id":"a","method":"ping"}\n'
             b'{"jsonrpc":"2.0","method":"notifications/x"}\n' + _PING)
    assert [f["id"] for f in frames] == ["a", 99]  # the notification: silent
    assert all(f["error"]["code"] == mcp_server.ERR_INTERNAL for f in frames)
    assert "Traceback" in err.getvalue()


def test_frames_are_ascii_even_for_non_ascii_text(tmp_path):
    srv = mcp_server.MCPServer(root=str(tmp_path))
    srv._runner = lambda argv, root: (0, "naïve — ✓", "")
    frames = _serve_bytes(
        srv, json.dumps(_init()).encode() + b"\n"
        + b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":'
          b'{"name":"truequery_rules","arguments":{}}}\n')
    assert "naïve — ✓" in _text(frames[1]["result"])


# --- Blocker 3 (and nit 16): the jail covers settings and parent folders --


@needs_symlinks
def test_data_md_and_contracts_dir_linked_out_are_not_read(tmp_path):
    out = tmp_path / "outside"
    _w(out / "DATA.md", "# x\n\n```tq-config\ndialect: postgres\n```\n")
    _w(out / "cdir" / "s.yaml", WIDGETS_CONTRACT.replace("widgets", "secret_link_table"))
    proj = tmp_path / "proj"
    _w(proj / "q.sql", "SELECT ref FROM secret_link_table;\n")
    (proj / "DATA.md").symlink_to(out / "DATA.md")
    (proj / "contracts").symlink_to(out / "cdir")
    srv = _server(proj)

    ctx = _text(_call(srv, "truequery_context", {}))
    assert "dialect=postgres" not in ctx
    assert "secret_link_table" not in ctx
    assert "No usable DATA.md or contracts" in ctx  # round 3, nit 4
    assert "outside the project root: DATA.md, contracts/s.yaml" in ctx

    rev = _call(srv, "truequery_review", {})
    assert "contracts for 0 of 1 table" in _text(rev)
    assert _first(rev) == "not everything could be checked: see Not checked below"


@needs_symlinks
def test_contract_and_metric_links_out_are_skipped_not_called_invalid(tmp_path):
    _w(tmp_path / "creds", "aws_secret=AKIAEXAMPLE\n: : :\n")
    _w(tmp_path / "ok.yaml", WIDGETS_CONTRACT)
    proj = tmp_path / "proj"
    _w(proj / "q.sql", "SELECT ref FROM widgets;\n")
    (proj / "contracts").mkdir()
    (proj / "metrics").mkdir()
    (proj / "contracts" / "widgets.yaml").symlink_to(tmp_path / "ok.yaml")
    (proj / "contracts" / "a.yaml").symlink_to(tmp_path / "creds")
    (proj / "metrics" / "m.yaml").symlink_to(tmp_path / "creds")
    text = _text(_call(_server(proj), "truequery_review", {}))
    assert "contracts for 0 of 1 table" in text
    assert "invalid contract" not in text
    assert "invalid metric" not in text
    assert "AKIAEXAMPLE" not in text
    assert ("3 files outside the project root: contracts/a.yaml, "
            "contracts/widgets.yaml, metrics/m.yaml") in text


def test_contract_in_a_folder_above_the_root_changes_nothing(tmp_path):
    _w(tmp_path / "contracts" / "widgets.yaml", WIDGETS_CONTRACT)
    proj = tmp_path / "proj"
    _w(proj / "DATA.md", SQLITE_DATA_MD)
    _w(proj / "models" / "w.sql", WARN_SQL)
    res = _call(_server(proj), "truequery_detect", {"paths": ["models"]})
    assert "sql/group-by-bare-column" in _text(res)
    assert _first(res).startswith("findings reported")


def test_cli_upward_lookup_is_unchanged(tmp_path, monkeypatch, capsys):
    # The jail is for `truequery mcp` only: the CLI still finds contracts/
    # in a parent folder (examples/shop keeps contracts next to dbt_repo/).
    _w(tmp_path / "contracts" / "widgets.yaml", WIDGETS_CONTRACT)
    proj = tmp_path / "proj"
    _w(proj / "DATA.md", SQLITE_DATA_MD)
    _w(proj / "models" / "w.sql", WARN_SQL)
    monkeypatch.chdir(proj)
    keylookup.clear_cache()
    cli.main(["detect", "models"])
    out = capsys.readouterr().out
    assert "[sql/group-by-bare-column]" not in out
    # Since W3-4 amendment 3 the quiet is said, offline, in one line.
    assert ("sql/group-by-bare-column on models/w.sql:1 (key widgets (ref) from a "
            "contract): cleared by a declared key, not checked against the data.") in out


def test_jail_restores_every_loader(tmp_path):
    names = [(P, "load_config"), (P, "load_contract"),
             (P, "load_contracts_reporting"), (P, "discover"),
             (keylookup, "load_config"), (keylookup, "_nearest"),
             (keylookup, "load_contracts_reporting"),
             (contract_v2, "load_metric"),
             (contract_v2, "load_metrics_reporting"), (cli, "run")]
    before = [getattr(m, n) for m, n in names]
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    _call(_server(tmp_path), "truequery_review", {})
    assert [getattr(m, n) for m, n in names] == before


# --- Item 4: nothing written to fd 1 reaches the frame stream -------------


def test_fd1_writes_from_c_code_do_not_reach_the_frames(tmp_path):
    script = (
        f"import os, sys; sys.path.insert(0, {SRC!r})\n"
        "from truequery import mcp_server as M\n"
        f"srv = M.MCPServer(root={str(tmp_path)!r})\n"
        "def noisy(argv, root):\n"
        "    os.write(1, b'\\r 14% progress bar\\n')\n"
        "    return 0, 'ok', ''\n"
        "srv._runner = noisy\n"
        "sys.exit(srv.serve())\n"
    )
    frames_in = (json.dumps(_init()) + "\n" + json.dumps({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_rules", "arguments": {}}}) + "\n")
    proc = subprocess.run([sys.executable, "-I", "-c", script],
                          input=frames_in.encode(), capture_output=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    lines = [ln for ln in proc.stdout.split(b"\n") if ln]
    assert len(lines) == 2
    assert [json.loads(ln)["id"] for ln in lines] == [1, 2]
    assert b"progress bar" in proc.stderr


def test_duckdb_progress_bar_is_off_in_both_openers(tmp_path):
    pytest.importorskip("duckdb")
    from truequery import verify as V

    data = _w(tmp_path / "a.csv", "id\n1\n")
    con = V.open_duckdb_for_files([str(data)])
    assert con.execute(
        "SELECT current_setting('enable_progress_bar')").fetchone()[0] is False
    import duckdb
    db = tmp_path / "x.duckdb"
    duckdb.connect(str(db)).close()
    con = V.open_duckdb_database(str(db))
    assert con.execute(
        "SELECT current_setting('enable_progress_bar')").fetchone()[0] is False


# --- Item 5: 2026-07-28 result fields -------------------------------------


def _meta(version="2026-07-28") -> dict:
    return {"_meta": {mcp_server.META_PROTOCOL_KEY: version}}


def test_2026_results_carry_result_type_and_cache_hints(tmp_path):
    srv = mcp_server.MCPServer(root=str(tmp_path))
    srv._runner = lambda argv, root: (0, "ok", "")
    disc = srv.handle_message({"jsonrpc": "2.0", "id": 1,
                               "method": "server/discover", "params": _meta()})
    lst = srv.handle_message({"jsonrpc": "2.0", "id": 2,
                              "method": "tools/list", "params": _meta()})
    call = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                               "params": {**_meta(), "name": "truequery_rules",
                                          "arguments": {}}})
    ping = srv.handle_message({"jsonrpc": "2.0", "id": 4, "method": "ping",
                               "params": _meta()})
    for res in (disc["result"], lst["result"]):
        assert res["resultType"] == "complete"
        assert res["ttlMs"] == 0 and res["cacheScope"] in ("public", "private")
    assert call["result"]["resultType"] == "complete"
    assert "ttlMs" not in call["result"]
    assert ping["result"] == {"resultType": "complete"}


def test_handshake_results_have_no_2026_fields(tmp_path):
    srv = _server(tmp_path)
    srv._runner = lambda argv, root: (0, "ok", "")
    lst = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    call = srv.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                               "params": {"name": "truequery_rules", "arguments": {}}})
    ping = srv.handle_message({"jsonrpc": "2.0", "id": 4, "method": "ping"})
    for res in (lst["result"], call["result"], ping["result"]):
        assert not {"resultType", "ttlMs", "cacheScope"} & set(res)


# --- Item 6: the cap keeps the receipt ------------------------------------


def test_cap_keeps_first_line_and_receipt_and_names_the_argument():
    findings = "\n".join(
        f"models/q{i:03}.sql:1:24 [error] sql/not-in-nullable-subquery — x"
        for i in range(400))
    receipt = ("TrueQuery receipt\nChecked      400 SQL files\n"
               "Not checked  1 file that didn't parse: models/zz_broken.sql")
    srv = mcp_server.MCPServer(root=str(REPO), max_output_chars=5_000)
    srv._runner = lambda argv, root: (1, findings + "\n\n" + receipt + "\n", "")
    srv.handle_message(_init())
    text = _text(_call(srv, "truequery_review", {}))
    assert len(text) <= 5_000
    assert text.splitlines()[0] == "findings reported: review the details below"
    assert text.endswith(receipt)
    assert "findings (" in text and "left out" in text
    assert "`paths`" in text
    assert "dataset names" not in text and "target path" not in text


def test_cap_names_datasets_for_verify():
    text = mcp_server._cap_output("head\n" + "x\n" * 2000 + "last line",
                                  limit=500, tool_name="truequery_verify")
    assert text.endswith("last line") and "`datasets`" in text


# --- Items 7 and 8, nits 9, 10 and the Cursor note: --print-config ---------


def _print_config(client, capsys) -> str:
    assert cli.main(["mcp", "--print-config", client]) == 0
    return capsys.readouterr().out


def test_vscode_leads_with_the_native_copilot_block(capsys):
    out = _print_config("vscode", capsys)
    first_block = out[out.index("{"):]
    assert first_block.lstrip().startswith('{\n  "mcpServers"')
    assert out.index("mcpServers") < out.index('"servers"')
    assert "deprecated" in out and "February 2027" in out
    assert "code.visualstudio.com/docs/agents/reference/mcp-configuration" in out


def test_windsurf_is_dropped_for_beta1(capsys):
    assert "windsurf" not in mcp_server.CLIENTS
    assert cli.main(["mcp", "--print-config", "windsurf"]) == 2
    assert "antigravity" in capsys.readouterr().err


def test_claude_scope_wording_and_project_dir_note(capsys):
    out = _print_config("claude", capsys)
    assert "local/project scope" not in out
    assert "local scope (you only, this project; stored in ~/.claude.json)" in out
    assert "--scope project" in out
    assert "CLAUDE_PROJECT_DIR" in out


def test_codex_prints_the_current_doc_url(capsys):
    out = _print_config("codex", capsys)
    assert "https://learn.chatgpt.com/docs/extend/mcp" in out
    assert "developers.openai.com" not in out


def test_cursor_user_block_has_no_workspace_root(capsys):
    out = _print_config("cursor", capsys)
    project = out[:out.index("~/.cursor/mcp.json")]
    user = out[out.index("~/.cursor/mcp.json"):]
    assert "Project file `.cursor/mcp.json`" in project
    assert "${workspaceFolder}" in project
    assert "${workspaceFolder}" not in user and '"--root"' not in user


def test_root_defaults_to_claude_project_dir(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(mcp_server.MCPServer, "serve",
                        lambda self: seen.setdefault("root", self.root) and 0)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    monkeypatch.chdir(REPO)
    cli.main(["mcp"])
    assert seen["root"] == os.path.realpath(tmp_path)
    seen.clear()
    other = tmp_path / "other"
    other.mkdir()
    cli.main(["mcp", "--root", str(other)])  # --root still wins
    assert seen["root"] == os.path.realpath(other)


# --- Nits 11 and 12: error codes ------------------------------------------


def test_request_before_initialize_is_32600(tmp_path):
    srv = mcp_server.MCPServer(root=str(tmp_path))
    r = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r["error"]["code"] == -32600
    assert "initialize" in r["error"]["message"]


def test_null_id_is_refused(tmp_path):
    r = mcp_server.MCPServer(root=str(tmp_path)).handle_message(
        {"jsonrpc": "2.0", "id": None, "method": "ping"})
    assert r["error"]["code"] == mcp_server.ERR_INVALID_REQUEST
    assert r["id"] is None and "null" in r["error"]["message"]


# --- Nits 13 and 14: docs -------------------------------------------------


def test_docs_exit_code_and_download_wording():
    checker = (REPO / "docs" / "checker.md").read_text(encoding="utf-8")
    assert "0 means no findings at or above\n  `--fail-on`" in checker
    mcp_doc = (REPO / "docs" / "mcp.md").read_text(encoding="utf-8")
    assert "downloads TrueQuery from PyPI the first time" in mcp_doc
    assert "%USERPROFILE%" not in mcp_doc
    assert "~/.codeium" not in mcp_doc


# --- Nit 15: control characters in arguments ------------------------------


@pytest.mark.parametrize("tool,args", [
    ("truequery_detect", {"paths": ["models\nVerified     x"]}),
    ("truequery_context", {"target": "q.sql\rFound        nothing"}),
    ("truequery_rules", {"slug": "sql/not-in-nullable-subquery\n"}),
    ("truequery_verify", {"datasets": ["orders\n"]}),
])
def test_control_characters_are_refused_and_quoted(tmp_path, tool, args):
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    res = _call(_server(tmp_path), tool, args)
    assert res["isError"] is True
    text = _text(res)
    assert "\nVerified" not in text and "\rFound" not in text
    assert "\\n" in text or "\\r" in text or "invalid" in text


# --- Polish 1 to 4 ---------------------------------------------------------


def test_context_with_only_invalid_contracts_says_they_are_invalid(tmp_path):
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    _w(tmp_path / "contracts" / "bad.yaml", "version: 2\ndataset: x\n")
    text = _text(_call(_server(tmp_path), "truequery_context", {}))
    assert "No DATA.md and no contracts found" not in text
    assert "1 contract file is invalid" in text
    assert "truequery contract validate" in text


def test_context_says_who_runs_init(tmp_path):
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    text = _text(_call(_server(tmp_path), "truequery_context", {}))
    assert "ask the user to run `truequery init`" in text
    assert "on the CLI" not in text


def test_verify_without_contracts_says_it_once_and_points_to_init(tmp_path):
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    text = _text(_call(_server(tmp_path), "truequery_verify", {}))
    assert text.splitlines()[0] == "nothing verified: no contract points at local data"
    assert text.count("no contract points at local data") == 1
    assert "no data read" not in text
    assert "truequery init --from" in text


def test_rules_say_where_rules_are_switched(tmp_path):
    _w(tmp_path / "q.sql", "SELECT 1;\n")
    text = _text(_call(_server(tmp_path), "truequery_rules", {}))
    assert "switched on or off in DATA.md" in text
    assert "MCP tools never edit" in text
