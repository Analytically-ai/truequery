"""Tests for `truequery hook --harness antigravity` (W1-9).

Recorded Antigravity payloads come from https://antigravity.google/docs/hooks
(camelCase protojson: rootConversationId, conversationId, hookEventName, cwd,
workspacePaths, toolCall.{name,args}, result, continuationActive).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from truequery import cli, hook

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / "smoke"

# Recorded byte-for-byte outputs of Claude Code, Codex and Muse from the
# unmodified base engine (origin/next) before adding the Antigravity harness.
BASE_HOOK_OUTPUTS = {
  "claude": {
    "1_write_bad": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] 1 new finding in models/bad.sql\\n- models/bad.sql:1 [sql/unguarded-update-delete] no WHERE: every row is affected (fix: add a WHERE predicate; if every row really should change, say so in a comment so the intent is clear)\\nTriage: fix it; or ignore narrowly (`truequery ignore add sql/unguarded-update-delete models/bad.sql:1 --reason \\\"...\\\"` \\u2014 line scope only); or ask once. File-level ignores need a human.\"}}\n",
    "2_write_good": "",
    "3_shell_write": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] 1 new finding in models/shell.sql\\n- models/shell.sql:1 [sql/unguarded-update-delete] no WHERE: every row is affected (fix: add a WHERE predicate, or use TRUNCATE if you mean the whole table)\\nTriage: fix it; or ignore narrowly (`truequery ignore add sql/unguarded-update-delete models/shell.sql:1 --reason \\\"...\\\"` \\u2014 line scope only); or ask once. File-level ignores need a human.\"}}\n",
    "4_stop_open": "",
    "5_stop_again": "",
    "6a_edit_bad_fixed": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] checked models/bad.sql (file evidence): no new findings.\"}}\n",
    "6b_edit_shell_fixed": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] checked models/shell.sql (file evidence): no new findings.\"}}\n",
    "6c_stop_after_fix": ""
  },
  "codex": {
    "1_write_bad": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] 1 new finding in models/bad.sql\\n- models/bad.sql:1 [sql/unguarded-update-delete] no WHERE: every row is affected (fix: add a WHERE predicate; if every row really should change, say so in a comment so the intent is clear)\\nTriage: fix it; or ignore narrowly (`truequery ignore add sql/unguarded-update-delete models/bad.sql:1 --reason \\\"...\\\"` \\u2014 line scope only); or ask once. File-level ignores need a human.\"}}\n",
    "2_write_good": "",
    "4_stop_open": "{\"decision\": \"block\", \"reason\": \"[TrueQuery] stop pass \\u00b7 2 files touched\\n- models/bad.sql:1 [sql/unguarded-update-delete] no WHERE: every row is affected (fix: add a WHERE predicate; if every row really should change, say so in a comment so the intent is clear) (can't tell if new: no git history)\"}\n",
    "5_stop_again": "",
    "6a_edit_bad_fixed": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] checked models/bad.sql (file evidence): no new findings.\"}}\n",
    "6c_stop_after_fix": ""
  },
  "muse": {
    "1_write_bad": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] 1 new finding in models/bad.sql\\n- models/bad.sql:1 [sql/unguarded-update-delete] no WHERE: every row is affected (fix: add a WHERE predicate; if every row really should change, say so in a comment so the intent is clear)\\nTriage: fix it; or ignore narrowly (`truequery ignore add sql/unguarded-update-delete models/bad.sql:1 --reason \\\"...\\\"` \\u2014 line scope only); or ask once. File-level ignores need a human.\"}}\n",
    "2_write_good": "",
    "3_shell_write": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] 1 new finding in models/shell.sql\\n- models/shell.sql:1 [sql/unguarded-update-delete] no WHERE: every row is affected (fix: add a WHERE predicate, or use TRUNCATE if you mean the whole table)\\nTriage: fix it; or ignore narrowly (`truequery ignore add sql/unguarded-update-delete models/shell.sql:1 --reason \\\"...\\\"` \\u2014 line scope only); or ask once. File-level ignores need a human.\"}}\n",
    "4_stop_open": "",
    "5_stop_again": "",
    "6a_edit_bad_fixed": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] checked models/bad.sql (file evidence): no new findings.\"}}\n",
    "6b_edit_shell_fixed": "{\"hookSpecificOutput\": {\"hookEventName\": \"PostToolUse\", \"additionalContext\": \"[TrueQuery] checked models/shell.sql (file evidence): no new findings.\"}}\n",
    "6c_stop_after_fix": ""
  }
}


def _run_hook(harness: str, payload_text: str, cwd: Path, *,
              extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("MUSE_SESSION_ID", None)
    env["XDG_CONFIG_HOME"] = str(cwd / "_xdg_cfg")
    env["XDG_CACHE_HOME"] = str(cwd / "_xdg_cache")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "truequery.cli", "hook", "--harness", harness],
        cwd=str(cwd),
        input=payload_text,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _smoke_prepare(folder: Path) -> Path:
    spec = importlib.util.spec_from_file_location("w19_smoke_run", KIT / "run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.prepare(folder)


def _smoke_grade(folder: Path, *, by_hook: bool = False) -> dict:
    spec = importlib.util.spec_from_file_location("w19_smoke_grade", KIT / "grade.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.grade(folder, by_hook=by_hook)


def test_detect_harness_and_session_key_for_antigravity():
    p = {
        "hookEventName": "PostToolUse",
        "rootConversationId": "root-conv-1",
        "conversationId": "sub-conv-2",
        "toolCall": {"id": "t1", "name": "write_file", "args": {"Path": "a.sql"}},
    }
    assert hook.detect_harness(p) == "antigravity"
    assert hook.session_key("antigravity", p) == "root-conv-1"
    p2 = {
        "hookEventName": "SessionStart",
        "conversationId": "conv-only",
    }
    assert hook.detect_harness(p2) == "antigravity"
    assert hook.session_key("antigravity", p2) == "conv-only"


def test_cli_accepts_antigravity_harness():
    parser = cli.build_parser()
    args = parser.parse_args(["hook", "--harness", "antigravity"])
    assert args.harness == "antigravity"


def test_antigravity_session_start_writes_in_project_not_plugin_dir(tmp_path):
    """Hooks run with the plugin folder as process cwd; .truequery/ must go in
    payload cwd (or workspacePaths[0]), never the plugin folder."""
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    proj_cwd = _smoke_prepare(tmp_path / "shop_cwd")
    proj_ws = _smoke_prepare(tmp_path / "shop_ws")

    # 1. Payload with cwd
    p1 = {
        "hookEventName": "SessionStart",
        "rootConversationId": "root-1",
        "conversationId": "conv-1",
        "cwd": str(proj_cwd),
        "workspacePaths": [str(proj_cwd)],
    }
    proc1 = _run_hook("antigravity", json.dumps(p1), cwd=plugin_dir)
    assert proc1.returncode == 0, proc1.stderr
    doc1 = json.loads(proc1.stdout)
    assert doc1 == {} or "injectSteps" in doc1
    assert (proj_cwd / ".truequery" / "session.json").is_file()
    assert not (plugin_dir / ".truequery").exists()

    # 2. Payload without cwd -> falls back to workspacePaths[0]
    p2 = {
        "hookEventName": "SessionStart",
        "conversationId": "conv-2",
        "workspacePaths": [str(proj_ws)],
    }
    proc2 = _run_hook("antigravity", json.dumps(p2), cwd=plugin_dir)
    assert proc2.returncode == 0, proc2.stderr
    assert json.loads(proc2.stdout) == {}
    assert (proj_ws / ".truequery" / "session.json").is_file()
    assert not (plugin_dir / ".truequery").exists()


def test_antigravity_smoke_write_shell_and_stop(tmp_path):
    """Full smoke scenario on a prepared shop folder, invoked from plugin_dir."""
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    shop = _smoke_prepare(tmp_path / "shop")

    # 1. SessionStart
    p_start = {
        "hookEventName": "SessionStart",
        "rootConversationId": "ag-smoke-1",
        "conversationId": "ag-smoke-1",
        "cwd": str(shop),
        "workspacePaths": [str(shop)],
    }
    r = _run_hook("antigravity", json.dumps(p_start), cwd=plugin_dir)
    assert r.returncode == 0 and json.loads(r.stdout) == {}

    # 2. write_file of draft_a.sql -> static checks only (quiet, returns {})
    p_write = {
        "hookEventName": "PostToolUse",
        "rootConversationId": "ag-smoke-1",
        "conversationId": "ag-smoke-1",
        "cwd": str(shop),
        "workspacePaths": [str(shop)],
        "toolCall": {
            "id": "call_1",
            "name": "write_file",
            "args": {"Path": str(shop / "draft_a.sql")},
        },
        "result": "Wrote draft_a.sql",
    }
    r = _run_hook("antigravity", json.dumps(p_write), cwd=plugin_dir)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {}

    # 3. run_command running draft_a.sql via sqlite3 -> overwriteResult appends finding
    orig_out = "1|Avery|440|5\n2|Blake|400|4\n3|Casey|190|4\n4|Devon|90|4"
    p_cmd_a = {
        "hookEventName": "PostToolUse",
        "rootConversationId": "ag-smoke-1",
        "conversationId": "ag-smoke-sub",
        "cwd": str(shop),
        "workspacePaths": [str(shop)],
        "toolCall": {
            "id": "call_2",
            "name": "run_command",
            "args": {
                "CommandLine": "sqlite3 data/shop.sqlite < draft_a.sql",
                "Cwd": str(shop),
            },
        },
        "result": orig_out,
    }
    r = _run_hook("antigravity", json.dumps(p_cmd_a), cwd=plugin_dir)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert list(doc.keys()) == ["overwriteResult"]
    assert doc["overwriteResult"].startswith(orig_out)
    assert "result/join-fanout" in doc["overwriteResult"]

    # 4. run_command running draft_b.sql via sqlite3 -> quiet ({})
    p_cmd_b = {
        "hookEventName": "PostToolUse",
        "rootConversationId": "ag-smoke-1",
        "conversationId": "ag-smoke-sub",
        "cwd": str(shop),
        "workspacePaths": [str(shop)],
        "toolCall": {
            "id": "call_3",
            "name": "run_command",
            "args": {
                "CommandLine": "sqlite3 data/shop.sqlite < draft_b.sql",
                "Cwd": str(shop),
            },
        },
        "result": "1|Avery|200|5\n2|Blake|200|4\n3|Casey|120|4\n4|Devon|90|4",
    }
    r = _run_hook("antigravity", json.dumps(p_cmd_b), cwd=plugin_dir)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {}

    # Evidence recorded in shop (by: hook), never in plugin_dir; grade --by-hook passes.
    assert not (plugin_dir / ".truequery").exists()
    grade = _smoke_grade(shop, by_hook=True)
    assert grade["passed"] is True, grade["problems"]


def test_antigravity_stop_continues_once_and_respects_continuation_active(tmp_path):
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    shop = _smoke_prepare(tmp_path / "shop")

    # Legacy TargetFile key on write_to_file records draft_a.sql as touched.
    p_write = {
        "hookEventName": "PostToolUse",
        "rootConversationId": "stop-1",
        "conversationId": "stop-1",
        "cwd": str(shop),
        "toolCall": {
            "id": "call_1",
            "name": "write_to_file",
            "args": {"TargetFile": str(shop / "draft_a.sql")},
        },
        "result": "Created file",
    }
    r = _run_hook("antigravity", json.dumps(p_write), cwd=plugin_dir)
    assert r.returncode == 0 and json.loads(r.stdout) == {}

    # Stop (continuationActive: false) -> runs stop_checks and asks to continue.
    p_stop = {
        "hookEventName": "Stop",
        "rootConversationId": "stop-1",
        "conversationId": "stop-1",
        "cwd": str(shop),
        "continuationActive": False,
        "terminationReason": "NO_TOOL_CALL",
    }
    r = _run_hook("antigravity", json.dumps(p_stop), cwd=plugin_dir)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert doc.get("decision") == "continue"
    assert "result/join-fanout" in doc.get("reason", "")

    # Stop with continuationActive: true and unchanged file -> same finding is
    # not sent twice (bounded by engine blocked signatures / MAX_CHAIN).
    p_stop_cont = {**p_stop, "continuationActive": True}
    r2 = _run_hook("antigravity", json.dumps(p_stop_cont), cwd=plugin_dir)
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout) == {}


def test_antigravity_continued_stop_rechecks_still_wrong_fix_and_bounds_chain(tmp_path):
    """S1: a continued turn with a still-wrong fix is re-checked and sent back
    within MAX_CHAIN; a fixed file passes quietly; a 12-Stop chain ends."""
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    shop = _smoke_prepare(tmp_path / "shop")

    # 1. Agent writes draft_a.sql, then hits Stop -> sent back with finding.
    def write_ev(path, text, cid="s1-recheck"):
        path.write_text(text, encoding="utf-8")
        p = {
            "hookEventName": "PostToolUse",
            "rootConversationId": cid,
            "conversationId": cid,
            "cwd": str(shop),
            "toolCall": {
                "id": "call_w",
                "name": "write_file",
                "args": {"Path": str(path)},
            },
            "result": "Wrote file",
        }
        r = _run_hook("antigravity", json.dumps(p), cwd=plugin_dir)
        assert r.returncode == 0, r.stderr

    def stop_ev(continued, cid="s1-recheck"):
        p = {
            "hookEventName": "Stop",
            "rootConversationId": cid,
            "conversationId": cid,
            "cwd": str(shop),
            "continuationActive": continued,
            "terminationReason": "NO_TOOL_CALL",
        }
        r = _run_hook("antigravity", json.dumps(p), cwd=plugin_dir)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    draft_a = shop / "draft_a.sql"
    orig_a = draft_a.read_text(encoding="utf-8")
    fixed_b = (shop / "draft_b.sql").read_text(encoding="utf-8")

    write_ev(draft_a, orig_a)
    d1 = stop_ev(False)
    assert d1.get("decision") == "continue"
    assert "result/join-fanout" in d1.get("reason", "")

    # 2. In the continued turn, agent edits draft_a.sql to a still-wrong query
    # (different SQL hash so it's a new attempt, still fans out orders).
    still_wrong = orig_a.replace("SUM(o.amount)", "SUM(o.amount * 1.0)")
    write_ev(draft_a, still_wrong)
    d2 = stop_ev(True)
    assert d2.get("decision") == "continue", (
        f"expected continued Stop to re-check still-wrong fix, got: {d2}"
    )
    assert "result/join-fanout" in d2.get("reason", "")

    # 3. Third Stop (continued, chain=2 <= MAX_CHAIN) reaches the retry cap
    # (3/3) and speaks, as Claude Code does; every continued Stop past
    # MAX_CHAIN returns {} (14-Stop chain ends after 2 continued Stops).
    third_wrong = orig_a.replace("SUM(o.amount)", "SUM(o.amount + 0)")
    write_ev(draft_a, third_wrong)
    d3 = stop_ev(True)
    assert d3.get("decision") == "continue", (
        f"expected retry-cap Stop to speak, got: {d3}"
    )
    assert "retry cap reached (3/3)" in d3.get("reason", "")

    extra_continues = 0
    for i in range(1, 12):
        mutated = orig_a.replace("SUM(o.amount)", f"SUM(o.amount + {i} - {i})")
        write_ev(draft_a, mutated)
        di = stop_ev(True)
        if di.get("decision") == "continue":
            extra_continues += 1
    assert extra_continues == 0, (
        f"expected 0 continues past MAX_CHAIN=2, got {extra_continues}"
    )

    # 4. Separate session: continued turn fixes the file -> Stop returns {}.
    write_ev(draft_a, orig_a, cid="s1-fixed")
    df1 = stop_ev(False, cid="s1-fixed")
    assert df1.get("decision") == "continue"
    write_ev(draft_a, fixed_b, cid="s1-fixed")
    df2 = stop_ev(True, cid="s1-fixed")
    assert df2 == {}


def test_antigravity_stop_delivers_user_config_change_note(tmp_path):
    """B1 (repro 1): a non-blocking Stop note (user config gaining
    allow_write_role mid-session) must be sent in Antigravity, once only."""
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    shop = _smoke_prepare(tmp_path / "shop")
    xdg_cfg = tmp_path / "xdg_config"
    xdg_cfg.mkdir()
    extra_env = {"XDG_CONFIG_HOME": str(xdg_cfg)}

    # 1. SessionStart records the empty user config baseline.
    p_start = {
        "hookEventName": "SessionStart",
        "rootConversationId": "ucfg-1",
        "conversationId": "ucfg-1",
        "cwd": str(shop),
    }
    r0 = _run_hook("antigravity", json.dumps(p_start), cwd=plugin_dir, extra_env=extra_env)
    assert r0.returncode == 0 and json.loads(r0.stdout) == {}

    # 2. Agent runs clean draft_b.sql through sqlite3.
    p_cmd = {
        "hookEventName": "PostToolUse",
        "rootConversationId": "ucfg-1",
        "conversationId": "ucfg-1",
        "cwd": str(shop),
        "toolCall": {
            "id": "call_b",
            "name": "run_command",
            "args": {"CommandLine": "sqlite3 data/shop.sqlite < draft_b.sql"},
        },
        "result": "1|Avery|200|5",
    }
    r1 = _run_hook("antigravity", json.dumps(p_cmd), cwd=plugin_dir, extra_env=extra_env)
    assert r1.returncode == 0 and json.loads(r1.stdout) == {}

    # 3. User config gains allow_write_role mid-session.
    tq_cfg = xdg_cfg / "truequery" / "config.yaml"
    tq_cfg.parent.mkdir(parents=True, exist_ok=True)
    tq_cfg.write_text(f"allow_write_role: {{{shop}: [shop]}}\n", encoding="utf-8")

    # 4. Stop delivers the config-change note; a second Stop is silent.
    p_stop = {
        "hookEventName": "Stop",
        "rootConversationId": "ucfg-1",
        "conversationId": "ucfg-1",
        "cwd": str(shop),
        "continuationActive": False,
        "terminationReason": "NO_TOOL_CALL",
    }
    rs1 = _run_hook("antigravity", json.dumps(p_stop), cwd=plugin_dir, extra_env=extra_env)
    assert rs1.returncode == 0, rs1.stderr
    d1 = json.loads(rs1.stdout)
    assert d1.get("decision") == "continue", f"expected config note at Stop, got: {d1}"
    assert "allow_write_role" in d1.get("reason", "")

    rs2 = _run_hook(
        "antigravity",
        json.dumps({**p_stop, "continuationActive": True}),
        cwd=plugin_dir,
        extra_env=extra_env,
    )
    assert rs2.returncode == 0, rs2.stderr
    assert json.loads(rs2.stdout) == {}


def test_antigravity_stop_delivers_retry_cap_after_sqlite_run_and_two_wrong_edits(tmp_path):
    """B1 (repro 2): sqlite3 run of draft_a (attempt 1/3) followed by two
    still-wrong edits in continued turns must deliver the retry-cap (3/3)
    message at Stop 3, and stay quiet at Stop 4+."""
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    shop = _smoke_prepare(tmp_path / "shop")
    draft_a = shop / "draft_a.sql"
    orig_a = draft_a.read_text(encoding="utf-8")

    def run_ev(payload):
        r = _run_hook("antigravity", json.dumps(payload), cwd=plugin_dir)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    # Initial write + sqlite3 run of draft_a.sql (attempt 1/3).
    run_ev({
        "hookEventName": "PostToolUse",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "toolCall": {"id": "c_w0", "name": "write_file", "args": {"Path": str(draft_a)}},
        "result": "Wrote file",
    })
    out_run = run_ev({
        "hookEventName": "PostToolUse",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "toolCall": {
            "id": "c0",
            "name": "run_command",
            "args": {"CommandLine": "sqlite3 data/shop.sqlite < draft_a.sql"},
        },
        "result": "1|Avery|440|5",
    })
    assert "result/join-fanout" in out_run.get("overwriteResult", "")

    stop1 = run_ev({
        "hookEventName": "Stop",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "continuationActive": False,
        "terminationReason": "NO_TOOL_CALL",
    })
    assert stop1.get("decision") == "continue"
    assert "attempt 1/3" in stop1.get("reason", "")

    # Continued turn 1: still-wrong edit 1 -> attempt 2/3.
    draft_a.write_text(orig_a.replace("SUM(o.amount)", "SUM(o.amount * 1.0)"), encoding="utf-8")
    run_ev({
        "hookEventName": "PostToolUse",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "toolCall": {"id": "c1", "name": "edit_file", "args": {"Path": str(draft_a)}},
        "result": "Edited",
    })
    stop2 = run_ev({
        "hookEventName": "Stop",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "continuationActive": True,
        "terminationReason": "NO_TOOL_CALL",
    })
    assert stop2.get("decision") == "continue"
    assert "attempt 2/3" in stop2.get("reason", "")

    # Continued turn 2: still-wrong edit 2 -> attempt 3/3 (retry cap reached!).
    draft_a.write_text(orig_a.replace("SUM(o.amount)", "SUM(o.amount + 0)"), encoding="utf-8")
    run_ev({
        "hookEventName": "PostToolUse",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "toolCall": {"id": "c2", "name": "edit_file", "args": {"Path": str(draft_a)}},
        "result": "Edited",
    })
    stop3 = run_ev({
        "hookEventName": "Stop",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "continuationActive": True,
        "terminationReason": "NO_TOOL_CALL",
    })
    assert stop3.get("decision") == "continue", f"expected retry-cap Stop 3 to speak, got: {stop3}"
    assert "retry cap reached (3/3)" in stop3.get("reason", "")

    # Stop 4 (continued past MAX_CHAIN) -> silent {}.
    stop4 = run_ev({
        "hookEventName": "Stop",
        "rootConversationId": "seq-1",
        "conversationId": "seq-1",
        "cwd": str(shop),
        "continuationActive": True,
        "terminationReason": "NO_TOOL_CALL",
    })
    assert stop4 == {}


@pytest.mark.parametrize(
    "payload",
    [
        {
            "hookEventName": "SessionStart",
            "rootConversationId": "nocwd-1",
            "conversationId": "nocwd-1",
        },
        {
            "hookEventName": "PostToolUse",
            "rootConversationId": "nocwd-2",
            "conversationId": "nocwd-2",
            "toolCall": {
                "id": "c1",
                "name": "write_file",
                "args": {"Path": "draft_a.sql"},
            },
            "result": "Wrote file",
        },
        {
            "hookEventName": "Stop",
            "rootConversationId": "nocwd-3",
            "conversationId": "nocwd-3",
            "continuationActive": False,
        },
    ],
)
def test_antigravity_without_cwd_or_workspace_writes_nothing_to_plugin_root(
    tmp_path, payload
):
    """S2: with no usable cwd or workspacePaths, antigravity must print {}
    and never write .truequery/ into the plugin root."""
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    r = _run_hook("antigravity", json.dumps(payload), cwd=plugin_dir)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {}
    assert not (plugin_dir / ".truequery").exists()


def test_antigravity_post_tool_use_preserves_result_on_static_finding(tmp_path):
    plugin_dir = tmp_path / "plugin_root"
    plugin_dir.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    bad = proj / "bad.sql"
    bad.write_text("UPDATE accounts SET balance = 0;\n", encoding="utf-8")

    payload = {
        "hookEventName": "PostToolUse",
        "conversationId": "static-1",
        "cwd": str(proj),
        "toolCall": {
            "id": "c1",
            "name": "edit_file",
            "args": {"Path": str(bad)},
        },
        "result": "Edited bad.sql successfully.",
    }
    r = _run_hook("antigravity", json.dumps(payload), cwd=plugin_dir)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    assert list(doc.keys()) == ["overwriteResult"]
    assert doc["overwriteResult"].startswith("Edited bad.sql successfully.\n\n")
    assert "sql/unguarded-update-delete" in doc["overwriteResult"]


@pytest.mark.parametrize("raw", ["", "   ", "{not json", "[]", "null", "42"])
def test_antigravity_empty_or_bad_input_prints_empty_json_object(tmp_path, raw):
    r = _run_hook("antigravity", raw, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {}


def test_antigravity_non_sql_tool_prints_empty_json_object(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "notes.txt").write_text("hello\n", encoding="utf-8")
    p = {
        "hookEventName": "PostToolUse",
        "conversationId": "noop-1",
        "cwd": str(proj),
        "toolCall": {
            "id": "c1",
            "name": "write_file",
            "args": {"Path": str(proj / "notes.txt")},
        },
        "result": "ok",
    }
    r = _run_hook("antigravity", json.dumps(p), cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {}
    assert not (proj / ".truequery").exists()


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
def test_existing_harnesses_are_byte_identical_to_base(tmp_path, harness):
    """Claude Code, Codex and Muse hook output must remain byte-identical to
    the recorded origin/next baseline."""
    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    bad = str(root / "models" / "bad.sql")
    good = str(root / "models" / "good.sql")
    extra_env = {"MUSE_SESSION_ID": "sim-muse"} if harness == "muse" else None

    def payload(event, tool=None, path=None, cmd=None):
        if harness == "claude":
            d = {"session_id": "sim", "hook_event_name": event}
            if event == "Stop":
                d["stop_hook_active"] = False
            elif tool == "shell":
                d.update(tool_name="Bash", tool_input={"command": cmd})
            else:
                d.update(tool_name="Write", tool_input={"file_path": path})
            return d
        if harness == "muse":
            d = {"session_id": "sim", "hook_event_name": event}
            if event == "Stop":
                d.update(tool_name="write_file", tool_input={"path": path or ""})
            elif tool == "shell":
                d.update(tool_name="bash", tool_input={"command": cmd})
            else:
                d.update(tool_name="write_file", tool_input={"path": path})
            return d
        d = {"session_id": "sim", "hook_event_name": event}
        if event != "Stop":
            rel = os.path.basename(path)
            d.update(tool_name="apply_patch", tool_input={
                "command": f"*** Update File: models/{rel}\n@@\n+-- edit\n"})
        return d

    got = {}

    def step(label, data):
        p = _run_hook(harness, json.dumps(data), cwd=root, extra_env=extra_env)
        assert p.returncode == 0, p.stderr
        got[label] = p.stdout.replace(str(root), "<ROOT>")

    Path(bad).write_text("UPDATE accounts SET balance = 0;\n", encoding="utf-8")
    step("1_write_bad", payload("PostToolUse", path=bad))
    Path(good).write_text("SELECT id, name FROM users WHERE active = 1;\n", encoding="utf-8")
    step("2_write_good", payload("PostToolUse", path=good))
    if harness != "codex":
        (root / "models" / "shell.sql").write_text("DELETE FROM t;\n", encoding="utf-8")
        step("3_shell_write", payload("PostToolUse", tool="shell",
                                      cmd="printf 'DELETE FROM t;\n' > models/shell.sql"))
    step("4_stop_open", payload("Stop", path=bad))
    step("5_stop_again", payload("Stop", path=bad))
    Path(bad).write_text("UPDATE accounts SET balance = 0 WHERE id = 7;\n", encoding="utf-8")
    if harness != "codex":
        (root / "models" / "shell.sql").write_text(
            "DELETE FROM t WHERE id = 1;\n", encoding="utf-8")
    step("6a_edit_bad_fixed", payload("PostToolUse", path=bad))
    if harness != "codex":
        step("6b_edit_shell_fixed",
             payload("PostToolUse", path=str(root / "models" / "shell.sql")))
    step("6c_stop_after_fix", payload("Stop", path=bad))

    assert got == BASE_HOOK_OUTPUTS[harness]
