"""The loop: session.json records each verify --query run, the retry cap
(3 per target, reset by a new session), the Stop hook's rules (block once,
nudge on edits and on files never run, silent at the cap, overrides never
a pass), and the narrow ignore."""

from __future__ import annotations

import io
import json

import pytest

from truequery import hook
from resultcheck_shop import make_shop, run_cli, write_data_md

pytest.importorskip("duckdb")

FAN = ("SELECT o.user_id, SUM(o.amount) AS revenue FROM orders o JOIN "
       "order_items i ON i.order_id = o.id GROUP BY o.user_id")
FIXED = ("SELECT o.user_id, SUM(o.amount) AS revenue FROM orders o WHERE EXISTS "
         "(SELECT 1 FROM order_items i WHERE i.order_id = o.id) GROUP BY o.user_id")


class Args:
    def __init__(self, harness):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, "project")


@pytest.fixture
def shop(tmp_path):
    root = make_shop(tmp_path)
    (root / "models").mkdir()
    return root


def write(root, sql, name="models/rev.sql"):
    (root / name).write_text(sql + "\n", encoding="utf-8")


def session(root):
    return json.loads((root / ".truequery" / "session.json").read_text())


def hook_event(root, monkeypatch, payload, harness="muse"):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin", lambda timeout=5.0: json.dumps(payload))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(Args(harness))
    text = out.getvalue()
    return json.loads(text) if text.strip() else None


def edit(root, monkeypatch, rel="models/rev.sql", sid="s1"):
    return hook_event(root, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(root / rel)}, "session_id": sid},
        harness="claude")


def stop(root, monkeypatch, harness="muse", sid="s1"):
    return hook_event(root, monkeypatch, {"hook_event_name": "Stop",
                                          "session_id": sid}, harness)


def verify(root, monkeypatch, *argv):
    return run_cli(["verify", "--query", "models/rev.sql", *argv], monkeypatch, root)


def test_three_attempts_then_cap(shop, monkeypatch):
    for i in range(3):
        write(shop, FAN + f" -- try {i}")
        edit(shop, monkeypatch)
        code, out, err = verify(shop, monkeypatch)
        assert code == 1
        entry = session(shop)["result_checks"]["models/rev.sql"]
        assert entry["attempts"] == i + 1
        assert entry["open_findings"] == ["result/join-fanout"]
        assert entry["cap_reached"] is (i == 2)
        assert set(entry) >= {"sql_sha256", "checked_at"}
    assert "retry cap reached (3/3): stop fixing and report the open findings" in out
    assert "retry cap reached (3/3)" in err
    assert stop(shop, monkeypatch) is None  # cap reached: Stop is silent


def test_same_sql_is_not_a_new_attempt(shop, monkeypatch):
    write(shop, FAN)
    verify(shop, monkeypatch)
    verify(shop, monkeypatch)
    assert session(shop)["result_checks"]["models/rev.sql"]["attempts"] == 1


def test_fix_clears_open_findings(shop, monkeypatch):
    write(shop, FAN)
    verify(shop, monkeypatch)
    write(shop, FIXED)
    code, out, _ = verify(shop, monkeypatch)
    entry = session(shop)["result_checks"]["models/rev.sql"]
    assert code == 0 and entry["attempts"] == 2 and entry["open_findings"] == []


def test_new_session_resets_the_cap(shop, monkeypatch):
    for i in range(3):
        write(shop, FAN + f" -- {i}")
        edit(shop, monkeypatch, sid="s1")
        verify(shop, monkeypatch)
    assert session(shop)["result_checks"]["models/rev.sql"]["cap_reached"]
    edit(shop, monkeypatch, sid="s2")  # the next session's first hook event
    assert session(shop)["result_checks"] == {}
    write(shop, FAN + " -- s2")
    verify(shop, monkeypatch)
    entry = session(shop)["result_checks"]["models/rev.sql"]
    assert entry["attempts"] == 1 and entry["cap_reached"] is False


def test_stop_blocks_once_on_open_findings(shop, monkeypatch):
    write(shop, FAN)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    out = stop(shop, monkeypatch)
    assert out["decision"] == "block"
    assert ("open result finding on models/rev.sql (attempt 1/3): "
            "result/join-fanout") in out["reason"]
    assert stop(shop, monkeypatch) is None  # once


def test_stop_nudges_when_edited_after_verify(shop, monkeypatch):
    write(shop, FAN)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    write(shop, FIXED)
    edit(shop, monkeypatch)
    out = stop(shop, monkeypatch)
    assert "decision" not in out  # a nudge, never a block
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "changed since its last `truequery verify --query`" in text
    assert stop(shop, monkeypatch) is None


@pytest.mark.parametrize("harness", ["muse", "claude", "codex"])
def test_stop_nudges_once_when_never_run(shop, monkeypatch, harness):
    write(shop, FIXED)
    edit(shop, monkeypatch)
    out = stop(shop, monkeypatch, harness=harness)
    assert "decision" not in out
    assert "wasn't run against the data this session" in \
        out["hookSpecificOutput"]["additionalContext"]
    assert stop(shop, monkeypatch, harness=harness) is None


def test_no_connection_no_change(tmp_path, monkeypatch):
    (tmp_path / "models").mkdir()
    write(tmp_path, FIXED)
    edit(tmp_path, monkeypatch)
    assert stop(tmp_path, monkeypatch) is None


def test_clean_verify_stop_silent(shop, monkeypatch):
    write(shop, FIXED)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    assert stop(shop, monkeypatch) is None


def test_narrow_ignore_is_an_override_not_a_pass(shop, monkeypatch):
    write(shop, FAN)
    edit(shop, monkeypatch)
    code, out, err = run_cli(["ignore", "add", "result/join-fanout",
                              "models/rev.sql:1", "--reason", "user: per-item"],
                             monkeypatch, shop)
    assert code == 0, err
    code, out, _ = verify(shop, monkeypatch)
    assert code == 0
    assert "result/join-fanout on models/rev.sql ignored at the user's request" in out
    entry = session(shop)["result_checks"]["models/rev.sql"]
    assert entry["open_findings"] == [] and entry["overridden"] == ["result/join-fanout"]
    out = stop(shop, monkeypatch)
    assert "ignored by an override, not fixed" in \
        out["hookSpecificOutput"]["additionalContext"]


def test_allow_result_for_ad_hoc(shop, monkeypatch):
    code, out, _ = run_cli(["verify", "--sql", FAN, "--allow-result",
                            "result/join-fanout"], monkeypatch, shop)
    assert code == 0
    assert "Ignored      result/join-fanout on ad-hoc ignored at the user's request" in out
    code, _, err = run_cli(["verify", "--sql", FAN, "--allow-result", "sql/x"],
                           monkeypatch, shop)
    assert code == 2
    write(shop, FAN)
    code, _, err = verify(shop, monkeypatch, "--allow-result", "result/join-fanout")
    assert code == 2 and "ignore add" in err


def test_target_keys(shop, monkeypatch):
    run_cli(["verify", "--sql", FAN], monkeypatch, shop)
    run_cli(["verify", "--sql", FAN, "--target", "rev"], monkeypatch, shop)
    run_cli(["verify", "--sql", "SELECT 1 AS x", "--dataset", "orders",
             "--grain", "x"], monkeypatch, shop)
    assert set(session(shop)["result_checks"]) == {"ad-hoc", "rev", "orders"}


def test_session_link_not_followed(shop, monkeypatch, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (shop / ".truequery").mkdir(exist_ok=True)
    (shop / ".truequery" / "session.json").symlink_to(outside / "s.json")
    code, out, err = run_cli(["verify", "--sql", FAN], monkeypatch, shop)
    assert code == 1 and "session.json not written" in err
    assert not (outside / "s.json").exists()


def test_stop_never_imports_adapters(shop, monkeypatch):
    import sys
    write(shop, FAN)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    for name in [m for m in sys.modules if m.startswith("truequery.adapters")]:
        monkeypatch.delitem(sys.modules, name)
    stop(shop, monkeypatch)
    assert not [m for m in sys.modules if m.startswith("truequery.adapters")]
    write_data_md(shop)
