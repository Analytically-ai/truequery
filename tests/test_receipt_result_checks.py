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
    text = text.replace("stack: plain\n", "stack: plain\nhook_result_checks: "
                        f"{'true' if on else 'false'}\n")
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
                if "results against the data:" in line]
    # Static checks found nothing; the open result finding is still counted.
    assert receipt_lines(out, "Found") == [
        "Found        no static findings · 1 open result finding (see Result)"]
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
         "open_findings": ["result/value-not-in-column"], "overridden": [],
         "cap_reached": False, "capped": False}]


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
    assert ("Not checked  results against the data: c.sql (changed since "
            "its last check); d.sql (no check recorded yet); run `truequery "
            "verify --query <file>` on each read-only query before giving a "
            "number from it") in out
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
    assert "e.sql (no check recorded yet)" in out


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
            if "results against the data:" in x][0]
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
    assert summary["not_checked"] == [{"file": "a.sql", "action": True,
                                       "reason": "no check recorded yet"}]
    (proj / ".truequery" / "session.json").write_text("[1, 2]", "utf-8")
    assert hook.result_check_summary(str(proj), ["a.sql"],
                                     {"connections": {"x": {}}}) == {
        "checked": [], "not_checked": [], "inline_by_hook": 0,
        "database_read": False}


# -- the review's fix round ---------------------------------------------------
def test_an_override_is_never_shown_as_a_pass(proj, monkeypatch, capsys):
    setting(proj, True)
    write(proj, monkeypatch, "b.sql", FEMALE)
    assert cli.main(["ignore", "add", "result/value-not-in-column", "b.sql:1",
                     "--reason", "test"]) == 0
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < b.sql")
    out = review(monkeypatch, capsys, "b.sql")
    assert ("b.sql (by the hook, no open findings; overridden, not fixed: "
            "result/value-not-in-column)") in out
    doc = json.loads(review(monkeypatch, capsys, "--json", "b.sql"))
    assert doc["receipt"]["result_checks"]["checked"][0]["overridden"] == [
        "result/value-not-in-column"]


def test_allow_result_is_an_override_too(proj, monkeypatch, capsys):
    setting(proj, False)
    write(proj, monkeypatch, "b.sql", FEMALE)
    cli.main(["verify", "--query", "b.sql"])
    capsys.readouterr()
    cli.main(["verify", "--sql", (proj / "b.sql").read_text("utf-8"),
              "--target", "b.sql",
              "--allow-result", "result/value-not-in-column"])
    out = review(monkeypatch, capsys, "b.sql")
    assert "overridden, not fixed: result/value-not-in-column" in out


FAN = ("SELECT m.gender, SUM(v.visit_id) AS total FROM members m "
       "JOIN visits v ON v.member_id = m.member_id GROUP BY m.gender")


def test_a_capped_verify_is_not_a_check(proj, monkeypatch, capsys):
    """verify --query stopped by the extra-query budget: not "checked"."""
    from truequery import resultcheck as RC
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (0,))
    setting(proj, False)
    write(proj, monkeypatch, "a.sql", FAN)
    cli.main(["verify", "--query", "a.sql"])
    capsys.readouterr()
    sess = json.loads((proj / ".truequery" / "session.json").read_text())
    assert sess["result_checks"]["a.sql"].get("capped")
    out = review(monkeypatch, capsys, "a.sql")
    assert "a.sql (a time or query limit, or a failed query, stopped some checks)" in out
    assert "by verify --query" not in out


def test_retry_cap_is_named(proj, monkeypatch, capsys):
    setting(proj, False)
    for i in range(3):
        write(proj, monkeypatch, "b.sql", FEMALE + " " * i)
        cli.main(["verify", "--query", "b.sql"])
    out = review(monkeypatch, capsys, "b.sql")
    assert ("b.sql (by verify --query, open: result/value-not-in-column, "
            "retry cap reached)") in out


def test_jinja_and_write_files_get_their_own_reason(proj, monkeypatch, capsys):
    setting(proj, False)
    write(proj, monkeypatch, "j.sql", "SELECT * FROM {{ ref('members') }}")
    write(proj, monkeypatch, "w.sql", "DELETE FROM members")
    out = review(monkeypatch, capsys, "j.sql", "w.sql")
    line = [x for x in receipt_lines(out, "Not checked")
            if "results against the data:" in x][0]
    assert line == ("Not checked  results against the data: j.sql (a Jinja "
                    "template: check the compiled SQL (dbt compile)); w.sql "
                    "(not a read-only query)")


def test_sqlite3_with_the_setting_off_isnt_called_never_run(
        proj, monkeypatch, capsys):
    setting(proj, False)
    write(proj, monkeypatch, "a.sql", CLEAN)
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < a.sql")
    out = review(monkeypatch, capsys, "a.sql")
    assert "a.sql (no check recorded yet)" in out
    assert "never run" not in out


def test_skip_reason_beats_an_older_record(proj, monkeypatch, capsys):
    setting(proj, True)
    write(proj, monkeypatch, "e.sql", CLEAN)
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < e.sql")
    write(proj, monkeypatch, "e.sql", BROKEN)
    stop(proj, monkeypatch)
    out = review(monkeypatch, capsys, "e.sql")
    assert "e.sql (the hook couldn't check it: the query couldn't run)" in out


def test_scoped_review_knows_the_database_was_read(proj, monkeypatch, capsys):
    setting(proj, True)
    write(proj, monkeypatch, "a.sql", CLEAN)
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < a.sql")
    (proj / "other.sql").write_text(CLEAN + "\n", "utf-8")
    out = review(monkeypatch, capsys, "other.sql")
    assert "contracts against your data" in out
    assert "so none was read" not in out


def test_mcp_first_line_never_says_no_findings_on_open_results(
        proj, monkeypatch, capsys):
    from truequery import mcp_server as M
    setting(proj, True)
    write(proj, monkeypatch, "b.sql", FEMALE)
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < b.sql")
    out = review(monkeypatch, capsys, "b.sql")
    line, is_error = M._status_line("truequery_review", 0, str(proj), out)
    assert line == ("no static findings; open result findings: see Result "
                    "below") and not is_error


def test_files_verify_cant_run_get_exact_reasons(proj, monkeypatch, capsys):
    setting(proj, False)
    write(proj, monkeypatch, "e.sql", "")
    write(proj, monkeypatch, "m.sql", "SELECT 1; SELECT 2;")
    write(proj, monkeypatch, "c.sql", "-- only a comment")
    out = review(monkeypatch, capsys, "e.sql", "m.sql", "c.sql")
    assert "e.sql (no query in it)" in out
    assert "c.sql (no query in it)" in out
    assert "m.sql (more than one statement: check each on its own)" in out
    assert "verify --query <file>" not in out


def test_two_connections_no_default(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    (tmp_path / "DATA.md").write_text(
        "# x\n\n```tq-config\nconnections:\n  a: {kind: sqlite, path: a.db}\n"
        "  b: {kind: duckdb, path: b.duckdb}\n```\n", "utf-8")
    monkeypatch.chdir(tmp_path)
    write(tmp_path, monkeypatch, "w.sql", "DELETE FROM t")
    out = review(monkeypatch, capsys, "w.sql")
    assert "w.sql (not a read-only query)" in out


def test_mcp_review_names_the_mcp_tool(proj, monkeypatch, capsys):
    from truequery import mcp_server as M
    setting(proj, False)
    write(proj, monkeypatch, "a.sql", CLEAN)
    out = review(monkeypatch, capsys, "a.sql")
    adapted = M._adapt_mcp_output("truequery_review", out, ["review"],
                                  str(proj))
    assert "call truequery_verify_query on each read-only query" in adapted
    assert "truequery verify --query" not in adapted
