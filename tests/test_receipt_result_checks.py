"""The receipt (`truequery review`) says which `.sql` files were checked
against the data this session, by the hook or by `verify --query`, and
which weren't, with why. File and rule names only, never a value.
Fixture: tests/answercheck_fixture.py (SQLite only here)."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

import answercheck_fixture as F
from truequery import cli, hook

CLEAN = "SELECT COUNT(*) AS n FROM members"
FEMALE = ("SELECT SUM(CASE WHEN gender = 'Female' THEN 1 ELSE 0 END) AS women "
          "FROM members")
BROKEN = "SELECT no_such_column FROM members"


class Args:
    def __init__(self):
        self.harness, self.event, self.log_file, self.scope = (
            "claude", "auto", None, "project")


def setting(root: Path, on: bool) -> None:
    text = (root / "DATA.md").read_text("utf-8")
    text = "\n".join(line for line in text.split("\n")
                     if not line.startswith("hook_result_checks:"))
    if on:
        text = text.replace("stack: plain\n",
                            "stack: plain\nhook_result_checks: true\n")
    (root / "DATA.md").write_text(text, "utf-8")


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("TRUEQUERY_PLUGIN_VERSION", raising=False)
    root = F.make(tmp_path / "p", duck=False)
    monkeypatch.chdir(root)
    return root


def event(root, monkeypatch, payload):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin",
                        lambda timeout=5.0: json.dumps(payload))
    out, saved = io.StringIO(), sys.stdout
    sys.stdout = out
    try:
        hook.main(Args())
    finally:
        sys.stdout = saved
    return out.getvalue()


def write(root, monkeypatch, rel, sql):
    (root / rel).write_text(sql + "\n", "utf-8")
    event(root, monkeypatch, {"hook_event_name": "PostToolUse",
                              "tool_name": "Write",
                              "tool_input": {"file_path": str(root / rel)}})


def bash(root, monkeypatch, command):
    return event(root, monkeypatch, {"hook_event_name": "PostToolUse",
                                     "tool_name": "Bash",
                                     "tool_input": {"command": command}})


def stop(root, monkeypatch):
    return event(root, monkeypatch, {"hook_event_name": "Stop"})


def review(monkeypatch, capsys, *argv) -> str:
    capsys.readouterr()
    cli.main(["review", *argv])
    return capsys.readouterr().out


def receipt_lines(out: str, label: str) -> list[str]:
    return [line for line in out.split("\n") if line.startswith(label)]


def test_hook_checked_files_are_named(proj, monkeypatch, capsys):
    setting(proj, True)
    write(proj, monkeypatch, "a.sql", CLEAN)
    write(proj, monkeypatch, "b.sql", FEMALE)
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < a.sql")
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < b.sql")
    bash(proj, monkeypatch, 'sqlite3 data/a.sqlite "SELECT COUNT(*) FROM visits"')
    out = review(monkeypatch, capsys, "a.sql", "b.sql")
    result = receipt_lines(out, "Result")
    assert result[0] == (
        "Result       checked against the data: a.sql (by the hook, no "
        "findings); b.sql (by the hook, open: result/value-not-in-column)")
    assert result[1] == ("Result       the hook also checked 1 query run "
                         "inline with sqlite3 or duckdb")
    assert not [line for line in receipt_lines(out, "Not checked")
                if "against the data:" in line]
    # Result checks read the database: the data line only speaks of contracts.
    assert "contracts against your data: no contract points" in out
    assert "so none was read" not in out


def test_no_value_from_the_data_in_the_receipt(proj, monkeypatch, capsys):
    setting(proj, True)
    write(proj, monkeypatch, "b.sql", FEMALE)
    hook_said = bash(proj, monkeypatch, "sqlite3 data/a.sqlite < b.sql")
    assert "result/value-not-in-column" in hook_said
    out = review(monkeypatch, capsys, "--json", "b.sql")
    doc = json.loads(out)
    text = json.dumps(doc["receipt"]["result_checks"])
    for row in F.rows()["members"]:
        for value in row:
            if isinstance(value, str) and value not in ("b.sql",):
                assert value not in text, value
    assert doc["receipt"]["result_checks"]["checked"] == [
        {"file": "b.sql", "by": "hook",
         "open_findings": ["result/value-not-in-column"],
         "cap_reached": False}]


def test_setting_off_verify_changed_and_never_run(proj, monkeypatch, capsys):
    setting(proj, False)
    for rel in ("a.sql", "c.sql", "d.sql"):
        write(proj, monkeypatch, rel, CLEAN)
    (proj / "untouched.sql").write_text(CLEAN + "\n", "utf-8")
    assert cli.main(["verify", "--query", "a.sql"]) == 0
    assert cli.main(["verify", "--query", "c.sql"]) == 0
    (proj / "c.sql").write_text(CLEAN + " WHERE member_id > 1\n", "utf-8")
    out = review(monkeypatch, capsys)
    assert receipt_lines(out, "Result") == [
        "Result       checked against the data: a.sql (by verify --query, "
        "no findings)"]
    assert ("Not checked  against the data: c.sql (changed since its last "
            "check); d.sql (never run against the data); run `truequery "
            "verify --query <file>` on each before giving a number from it"
            ) in out
    assert "untouched.sql" not in "".join(receipt_lines(out, "Not checked"))


def test_why_the_hook_couldnt_check(proj, monkeypatch, capsys):
    setting(proj, True)
    write(proj, monkeypatch, "e.sql", BROKEN)
    said = stop(proj, monkeypatch)
    assert "e.sql" in said  # Stop falls back to its nudge
    out = review(monkeypatch, capsys, "e.sql")
    assert ("e.sql (the hook couldn't check it: the query couldn't run)"
            in out)
    # Fixed, and checked by the hook at the next Stop: the reason is gone.
    write(proj, monkeypatch, "e.sql", CLEAN)
    stop(proj, monkeypatch)
    sess = json.loads((proj / ".truequery" / "session.json").read_text())
    assert "e.sql" not in sess["result_skipped"]
    out = review(monkeypatch, capsys, "e.sql")
    assert "e.sql (by the hook, no findings)" in out


def test_a_stale_skip_reason_isnt_shown(proj, monkeypatch, capsys):
    """The reason belongs to the text the hook tried; edited since, the
    file is plainly never run."""
    setting(proj, True)
    write(proj, monkeypatch, "e.sql", BROKEN)
    stop(proj, monkeypatch)
    setting(proj, False)
    (proj / "e.sql").write_text(CLEAN + "\n", "utf-8")
    out = review(monkeypatch, capsys, "e.sql")
    assert "e.sql (never run against the data)" in out


def test_no_database_no_result_lines(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    (tmp_path / "DATA.md").write_text("# x\n\n```tq-config\nstack: plain\n```\n",
                                      "utf-8")
    monkeypatch.chdir(tmp_path)
    write(tmp_path, monkeypatch, "a.sql", CLEAN)
    out = review(monkeypatch, capsys, "--json", "a.sql")
    assert json.loads(out)["receipt"]["result_checks"] is None
    out = review(monkeypatch, capsys, "a.sql")
    assert not receipt_lines(out, "Result")
    assert "so none was read" in out


def test_many_files_are_cut(proj, monkeypatch, capsys):
    setting(proj, False)
    for i in range(12):
        write(proj, monkeypatch, f"q{i:02d}.sql", CLEAN)
    out = review(monkeypatch, capsys)
    line = [x for x in receipt_lines(out, "Not checked")
            if "against the data:" in x][0]
    assert "q09.sql" in line and "q10.sql" not in line
    assert "and 2 more (--json lists all)" in line
    doc = json.loads(review(monkeypatch, capsys, "--json"))
    assert len(doc["receipt"]["result_checks"]["not_checked"]) == 12


def test_bad_session_fields_are_dropped(proj):
    (proj / ".truequery").mkdir(exist_ok=True)
    (proj / ".truequery" / "session.json").write_text(json.dumps({
        "touched": ["a.sql"], "result_skipped": {"a.sql": "nope", "b": {}},
        "result_checks": {"a.sql": []}}), "utf-8")
    sess = hook.load_session(str(proj))
    assert sess["result_skipped"] == {"b": {}}
    assert sess["result_checks"] == {}
    (proj / "a.sql").write_text(CLEAN + "\n", "utf-8")
    summary = hook.result_check_summary(str(proj), ["a.sql"],
                                        {"connections": {"x": {}}})
    assert summary["not_checked"] == [{"file": "a.sql",
                                       "reason": "never run against the data"}]
    (proj / ".truequery" / "session.json").write_text("[1, 2]", "utf-8")
    assert hook.result_check_summary(str(proj), ["a.sql"],
                                     {"connections": {"x": {}}}) == {
        "checked": [], "not_checked": [], "inline_by_hook": 0}
