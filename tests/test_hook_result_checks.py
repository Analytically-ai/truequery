"""`hook_result_checks: true`: the hook runs the result checks itself.

PostToolUse on a shell command that runs a `.sql` file or inline SQL with
sqlite3/duckdb against a declared connection; Stop on a touched `.sql`
file never checked or changed since. Silent when clean; the same finding
lines `verify --query` prints when not; today's nudge when it can't run.
With the setting off (or absent), output and session are exactly today's.
Fixture: tests/answercheck_fixture.py."""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import answercheck_fixture as F
from truequery import hook, hookquery as HQ, settings as S

pytest.importorskip("duckdb")

REPO = Path(__file__).resolve().parent.parent
SHIM = REPO / "plugin" / "scripts" / "tq-hook.sh"

NULL_SHAPE = ("SELECT country FROM tracks WHERE elevation IS NOT NULL "
              "ORDER BY elevation DESC LIMIT 1")
FEMALE = ("SELECT SUM(CASE WHEN gender = 'Female' THEN 1 ELSE 0 END) AS women "
          "FROM members")
CLEAN = "SELECT COUNT(*) AS n FROM members"
FAN = ("SELECT m.member_id, SUM(m.member_id) AS total FROM members m "
       "JOIN visits v ON v.member_id = m.member_id GROUP BY m.member_id")
EMAILS = [m[3] for m in F.rows()["members"]]


class Args:
    def __init__(self, harness="claude"):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, "project")


def setting(root: Path, value: str | None) -> None:
    text = (root / "DATA.md").read_text("utf-8")
    text = "\n".join(line for line in text.split("\n")
                     if not line.startswith("hook_result_checks:"))
    if value is not None:
        text = text.replace("stack: plain\n",
                            f"stack: plain\nhook_result_checks: {value}\n")
    (root / "DATA.md").write_text(text, "utf-8")


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("TRUEQUERY_PLUGIN_VERSION", raising=False)
    root = F.make(tmp_path / "p")
    setting(root, "true")
    return root


def event(root, monkeypatch, payload, harness="claude"):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin",
                        lambda timeout=5.0: json.dumps(payload))
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(Args(harness))
    text = out.getvalue()
    return json.loads(text) if text.strip() else None


def message(doc) -> str | None:
    if doc is None:
        return None
    if "reason" in doc:
        return doc["reason"]
    return doc["hookSpecificOutput"]["additionalContext"]


def bash(root, monkeypatch, command, workdir=None, harness="claude"):
    tool_input = {"command": command}
    if workdir is not None:
        tool_input["workdir"] = str(workdir)
    return message(event(root, monkeypatch, {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash" if harness == "claude" else "bash",
        "tool_input": tool_input}, harness))


def write(root, monkeypatch, sql, rel="q.sql"):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(sql + "\n", "utf-8")
    return message(event(root, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(root / rel)}}))


def stop(root, monkeypatch, continued=False, harness="claude"):
    payload = {"hook_event_name": "Stop"}
    if continued:
        payload["stop_hook_active"] = True
    doc = event(root, monkeypatch, payload, harness)
    return doc, message(doc)


def session(root):
    return json.loads((root / ".truequery" / "session.json").read_text())


def evidence(root):
    path = root / ".truequery" / "evidence.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def members_count(root):
    con = sqlite3.connect(root / "data" / "a.sqlite")
    try:
        return con.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    finally:
        con.close()


# -- the setting ---------------------------------------------------------------
def test_setting_layers_and_line(tmp_path, monkeypatch):
    import hashlib
    eff = S.effective(project={}, user={})
    assert eff.hook_result_checks is True  # on by default
    assert eff.settings_line() is None
    # A project that never set it keeps the fingerprint it had when the
    # default was off: no false "rule settings changed" after an update.
    before = json.dumps({"rules": eff.check_map(), "interrupt_edits": True},
                        sort_keys=True)
    assert eff.fingerprint() == hashlib.sha256(before.encode()).hexdigest()
    # An explicit true keeps its old fingerprint too.
    on = S.effective(project={"hook_result_checks": True}, user={})
    was = json.dumps({"rules": on.check_map(), "interrupt_edits": True,
                      "hook_result_checks": True}, sort_keys=True)
    assert on.fingerprint() == hashlib.sha256(was.encode()).hexdigest()
    off = S.effective(project={"hook_result_checks": False}, user={})
    assert off.hook_result_checks is False and off.fingerprint() != eff.fingerprint()
    assert "hook_result_checks: off (project config)" in off.settings_line()
    user = S.effective(project={}, user={"hook_result_checks": False})
    assert user.hook_result_source == "user" and not user.hook_result_checks
    assert S.effective(project={"hook_result_checks": False},
                       user={"hook_result_checks": True}
                       ).hook_result_checks is False
    with pytest.raises(Exception, match="hook_result_checks must be true"):
        S.effective(project={}, user={"hook_result_checks": "yes"})


def test_bad_value_is_a_config_error_said_once(proj, monkeypatch):
    setting(proj, "maybe")
    write(proj, monkeypatch, CLEAN)
    out = bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
    assert out is None  # a broken setting counts as off
    (proj / "x.sql").write_text("SELECT 1\n")
    first = write(proj, monkeypatch, CLEAN, "x.sql")
    assert first is None or "hook_result_checks" not in first
    # The edit's own pass says the config problem once.
    doc = event(proj, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(proj / "q.sql")}, "session_id": "s2"})
    assert "hook_result_checks must be true or false" in message(doc)
    doc = event(proj, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(proj / "q.sql")}, "session_id": "s2"})
    assert doc is None or "hook_result_checks" not in message(doc)


OFF_CASES = [
    ("write", NULL_SHAPE), ("bash", "sqlite3 data/a.sqlite < q.sql"),
    ("bash", "sqlite3 data/a.sqlite \"SELECT 1 FROM members WHERE gender = 'x'\""),
    ("bash", "cat > q.sql <<'EOF'\n" + FAN + "\nEOF\nsqlite3 data/a.sqlite < q.sql"),
    ("stop", None), ("stop", None),
]


def run_cases(root, monkeypatch):
    got = []
    for kind, arg in OFF_CASES:
        if kind == "write":
            got.append(write(root, monkeypatch, arg))
        elif kind == "bash":
            got.append(bash(root, monkeypatch, arg))
        else:
            got.append(stop(root, monkeypatch))
    s = session(root)
    s.pop("config_fp")  # same value; the paths in it differ
    s.pop("user_config_base")  # the user config's own fingerprint differs
    for entry in (s.get("result_checks") or {}).values():
        entry.pop("checked_at", None)  # a clock: may tick between projects
    return (json.dumps(got).replace(str(root), "ROOT"), s,
            (root / ".truequery" / "evidence.jsonl").exists())


def test_absent_is_on(tmp_path, monkeypatch):
    """On by default: a project that never sets it behaves as `true`."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    outs = {}
    for label, v in (("absent", None), ("true", "true")):
        root = F.make(tmp_path / label)
        setting(root, v)
        outs[label] = run_cases(root, monkeypatch)
    assert outs["absent"] == outs["true"]
    assert outs["absent"][2] is True  # the hook read the data


def test_off_is_the_old_behaviour(tmp_path, monkeypatch):
    """`false` in DATA.md or in the user config: nothing reads the data,
    and Stop nudges as before (the same output either way)."""
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    outs = {}
    for label in ("project", "user"):
        cfg = tmp_path / f"cfg-{label}"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
        if label == "user":
            (cfg / "truequery").mkdir(parents=True)
            (cfg / "truequery" / "config.yaml").write_text(
                "hook_result_checks: false\n")
        root = F.make(tmp_path / label)
        setting(root, "false" if label == "project" else None)
        outs[label] = run_cases(root, monkeypatch)
    assert outs["project"] == outs["user"]
    assert outs["project"][2] is False  # nothing ran against the data
    assert "wasn't run against the data" in outs["project"][0]


def test_off_sql_command_never_loads_session(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    root = F.make(tmp_path / "p")
    setting(root, "false")
    (root / "q.sql").write_text(NULL_SHAPE)
    assert bash(root, monkeypatch, "sqlite3 data/a.sqlite < q.sql") is None
    assert not (root / ".truequery").exists()


# -- command shapes --------------------------------------------------------------
SHAPES = [
    ("sqlite3 data/a.sqlite < q.sql", None),
    ("sqlite3 -readonly -header data/a.sqlite < q.sql", None),
    ("sqlite3 -json data/a.sqlite '.read q.sql'", None),
    ("sqlite3 data/a.sqlite \".read q.sql\" 2>/dev/null", None),
    ("cat q.sql | sqlite3 -header data/a.sqlite", None),
    ("cd data && sqlite3 a.sqlite < ../q.sql", None),
    ("cd data; sqlite3 -cmd '.mode box' a.sqlite < ../q.sql", None),
    ("sqlite3 a.sqlite < ../q.sql", "data"),
    ("sqlite3 {root}/data/a.sqlite < {root}/q.sql", None),
    ("sqlite3 data/a.sqlite < q.sql 2>&1 | head -5", None),
    ("duckdb data/a.duckdb < q.sql", None),
    ("duckdb -readonly data/a.duckdb -f q.sql", None),
    ("duckdb -json data/a.duckdb -c '.read q.sql'", None),
    ("cat q.sql | duckdb data/a.duckdb", None),
    ("sqlite3.exe data/a.sqlite < q.sql", None),
    ("/usr/bin/sqlite3 data/a.sqlite < q.sql", None),
    ("cat > q.sql <<'EOF'\nSELECT 1\nEOF\nsqlite3 data/a.sqlite < q.sql", None),
    ("echo start\nsqlite3 -header data/a.sqlite < q.sql", None),
]


@pytest.mark.parametrize("command,workdir", SHAPES)
def test_file_shapes(proj, monkeypatch, command, workdir):
    (proj / "q.sql").write_text(NULL_SHAPE + "\n")
    # A shell command spells a Windows path with forward slashes
    # (C:/…): a backslash is an escape to the shell, and to the hook.
    out = bash(proj, monkeypatch, command.format(root=proj.as_posix()),
               proj / workdir if workdir else None)
    assert out is not None, command
    assert out.startswith("[TrueQuery] q.sql [result/empty-result]")
    assert "[TrueQuery] q.sql [result/null-input-column]" in out
    assert "[TrueQuery] checked the result of q.sql read-only on connection" in out
    entry = session(proj)["result_checks"]["q.sql"]
    assert entry["by"] == "hook" and entry["attempts"] == 1
    assert entry["open_findings"] == ["result/empty-result",
                                      "result/null-input-column"]
    (rec,) = evidence(proj)
    assert rec["by"] == "hook" and rec["target"] == "q.sql"
    assert rec["connection"] == ("duck" if "duckdb" in command else "lite")


INLINE_SHAPES = [
    "sqlite3 data/a.sqlite \"{sql}\"",
    "sqlite3 -header -json data/a.sqlite \"{sql}\"",
    "duckdb data/a.duckdb -c \"{sql}\"",
    "duckdb -readonly data/a.duckdb \"{sql}\"",
    "sqlite3 data/a.sqlite <<'EOF'\n{sql};\nEOF",
    "duckdb data/a.duckdb <<EOF\n{sql}\nEOF",
]


@pytest.mark.parametrize("shape", INLINE_SHAPES)
def test_inline_shapes(proj, monkeypatch, shape):
    out = bash(proj, monkeypatch, shape.format(sql=NULL_SHAPE))
    # The empty result comes from a NULL test, so on an inline query only
    # the never-filled column is said.
    assert out.startswith("[TrueQuery] inline query [result/null-input-column]")
    assert "[result/empty-result]" not in out
    assert "checked the result of this inline query read-only" in out
    assert session(proj)["result_checks"] == {}
    (rec,) = evidence(proj)
    assert rec["inline"] is True and rec["target"] == "inline query"
    assert "DESC LIMIT" not in json.dumps(rec)  # never the SQL text
    # The same text: said once per session.
    assert bash(proj, monkeypatch, shape.format(sql=NULL_SHAPE)) is None


@pytest.mark.parametrize("command", [
    "sqlite3 other.sqlite < q.sql",            # not declared
    "sqlite3 data/a.sqlite .tables",
    "sqlite3 data/a.sqlite '.schema members'",
    "sqlite3 data/a.sqlite 'PRAGMA table_info(members)'",
    "sqlite3 $DB < q.sql",
    "sqlite3 data/a.sqlite < $F",
    "sqlite3 data/a.sqlite \"unbalanced < q.sql",
    "sqlite3 data/a.sqlite <<EOF\nSELECT $X FROM members\nEOF",
    "sqlite3 data/a.sqlite <<'EOF'\nSELECT 1\n",  # never closed
    "psql -f q.sql",
    # A heredoc that feeds another command is never taken for the query.
    "cat > notes.txt <<'EOF'\nSELECT 1 FROM members WHERE gender = 'x'\n"
    "EOF\nsqlite3 data/a.sqlite .tables",
    "sqlite3 data/a.sqlite \"SELECT 1 FROM members;\nDELETE FROM members\"",
    "echo sqlite3 is great",
    "python -c 'import sqlite3'",
    "sqlite3",
])
def test_ignored(proj, monkeypatch, command):
    (proj / "q.sql").write_text(NULL_SHAPE + "\n")
    shutil.copy(proj / "data" / "a.sqlite", proj / "other.sqlite")
    assert bash(proj, monkeypatch, command) is None
    assert evidence(proj) == []


def test_symlinks(proj, monkeypatch, tmp_path):
    (proj / "q.sql").write_text(NULL_SHAPE + "\n")
    os.symlink(proj / "data" / "a.sqlite", proj / "alias.db")
    assert "[result/empty-result]" in bash(proj, monkeypatch,
                                           "sqlite3 alias.db < q.sql")
    outside = tmp_path / "outside.sqlite"
    shutil.copy(proj / "data" / "a.sqlite", outside)
    os.symlink(outside, proj / "out.db")
    (proj / "r.sql").write_text(FEMALE + "\n")
    assert bash(proj, monkeypatch, "sqlite3 out.db < r.sql") is None
    # A .sql file linked from outside the project isn't read either.
    (tmp_path / "x.sql").write_text(FEMALE + "\n")
    os.symlink(tmp_path / "x.sql", proj / "x.sql")
    assert bash(proj, monkeypatch, "sqlite3 data/a.sqlite < x.sql") is None
    # A declared connection whose path links out of the project: ignored.
    text = (proj / "DATA.md").read_text().replace("data/a.sqlite", "out.db")
    (proj / "DATA.md").write_text(text)
    assert bash(proj, monkeypatch, "sqlite3 out.db < r.sql") is None


# -- clean, finding, the loop ----------------------------------------------------
def test_clean_is_silent_and_stop_says_nothing(proj, monkeypatch):
    assert write(proj, monkeypatch, CLEAN) is None
    assert bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql") is None
    entry = session(proj)["result_checks"]["q.sql"]
    assert entry["open_findings"] == [] and entry["by"] == "hook"
    assert stop(proj, monkeypatch) == (None, None)


@pytest.mark.parametrize("sql,rule,hint", [
    (FEMALE, "result/value-not-in-column",
     "  values in members.gender: 'F' 20 · 'M' 20"),
    (NULL_SHAPE, "result/null-input-column", None),
    (FAN, "result/join-fanout", None),
])
def test_finding_message_session_stop_block(proj, monkeypatch, sql, rule, hint):
    write(proj, monkeypatch, sql)
    out = bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
    assert f"[TrueQuery] q.sql [{rule}]" in out
    if hint:
        assert hint in out.split("\n")
    assert out.split("\n")[-1].startswith(
        "[TrueQuery] checked the result of q.sql read-only on connection "
        "lite (attempt 1/3)")
    assert rule in session(proj)["result_checks"]["q.sql"]["open_findings"]
    doc, text = stop(proj, monkeypatch)
    assert "[TrueQuery] open result finding on q.sql (attempt 1/3)" in text
    assert rule in text
    # Said once: the next Stop is silent.
    assert stop(proj, monkeypatch) == (None, None)
    # Re-running the same text doesn't run or say it again.
    assert bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql") is None


def test_stop_block_on_codex_and_muse(proj, monkeypatch):
    write(proj, monkeypatch, NULL_SHAPE)
    doc, text = stop(proj, monkeypatch, harness="muse")
    assert doc["decision"] == "block"
    assert text.startswith("[TrueQuery] q.sql [result/empty-result]")


def test_retry_cap(proj, monkeypatch):
    for i, sql in enumerate((NULL_SHAPE, NULL_SHAPE + " ", NULL_SHAPE + "  ")):
        write(proj, monkeypatch, sql)
        out = bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
        entry = session(proj)["result_checks"]["q.sql"]
        assert entry["attempts"] == i + 1
    assert entry["cap_reached"] is True
    assert out.split("\n")[-1] == ("[TrueQuery] retry cap reached (3/3): stop "
                                   "fixing and report the open findings in "
                                   "the receipt.")
    assert stop(proj, monkeypatch) == (None, None)  # silent at the cap, as today


def test_stop_cap_finding_is_said_not_blocking(proj, monkeypatch):
    """The review's p2 sequence: a finding from the hook's own Stop check at
    the retry cap is said, once per text, with the cap message."""
    sql = FEMALE + "\n"
    write(proj, monkeypatch, sql)
    doc, text = stop(proj, monkeypatch, harness="muse")
    assert doc["decision"] == "block" and "(attempt 1/3)" in text
    assert stop(proj, monkeypatch, continued=True, harness="muse") == (None, None)
    assert stop(proj, monkeypatch, harness="muse") == (None, None)  # unchanged
    texts = []
    for i in range(4):
        write(proj, monkeypatch, sql.replace("women", f"w{i}"))
        texts.append(stop(proj, monkeypatch, harness="muse"))
    doc, text = texts[0]
    assert doc["decision"] == "block" and "(attempt 2/3)" in text
    for doc, text in texts[1:]:  # attempts 3, 4, 5: at the cap
        assert "decision" not in doc  # said, never blocking
        lines = text.split("\n")
        assert lines[0].startswith(
            "[TrueQuery] q.sql [result/value-not-in-column] no row in members "
            "has gender = 'Female'")
        assert "  values in members.gender: 'F' 20 · 'M' 20" in lines
        assert lines[-1] == ("[TrueQuery] retry cap reached (3/3): stop fixing "
                             "and report the open findings in the receipt.")
    entry = session(proj)["result_checks"]["q.sql"]
    assert entry["cap_reached"] is True and entry["attempts"] == 5
    # Said once: the same text at the next Stop is silent.
    assert stop(proj, monkeypatch, harness="muse") == (None, None)
    # Fixed: recorded clean, nothing said.
    write(proj, monkeypatch, sql.replace("'Female'", "'F'"))
    assert stop(proj, monkeypatch, harness="muse") == (None, None)
    assert session(proj)["result_checks"]["q.sql"]["open_findings"] == []


def test_stop_block_line_with_setting_on(proj, monkeypatch):
    write(proj, monkeypatch, FEMALE)
    doc, text = stop(proj, monkeypatch)
    assert text.split("\n")[-1] == (
        "[TrueQuery] open result finding on q.sql (attempt 1/3): "
        "result/value-not-in-column — fix the query (TrueQuery re-checks it "
        "at the end of the turn; run `truequery verify --query q.sql` to see "
        "the rows), or ask the user if it is intended (row duplication, no "
        "rows, an empty column).")


def test_stop_block_line_postgres_default_keeps_verify(proj, monkeypatch):
    # The hook can't re-check on Postgres: the line still points at verify.
    write(proj, monkeypatch, NULL_SHAPE)
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
    text = (proj / "DATA.md").read_text().replace(
        "default_connection: lite", "default_connection: pg")
    (proj / "DATA.md").write_text(text)
    doc, text = stop(proj, monkeypatch)
    assert "fix and re-run `truequery verify --query q.sql`" in text


def test_inline_said_once_per_connection(proj, monkeypatch):
    sql = "SELECT member_id FROM members WHERE gender = 'Female'"
    assert "[result/value-not-in-column]" in bash(
        proj, monkeypatch, f'sqlite3 data/a.sqlite "{sql}"')
    assert bash(proj, monkeypatch, f'sqlite3 data/a.sqlite "{sql}"') is None
    out = bash(proj, monkeypatch, f'duckdb data/a.duckdb -c "{sql}"')
    assert "[result/value-not-in-column]" in out
    assert "on connection duck" in out


def test_long_command_is_skipped_fast(proj, monkeypatch):
    import time
    big = "sqlite3 data/a.sqlite \"SELECT member_id FROM members WHERE " \
          "gender = '" + "x" * (2 * 1024 * 1024) + "'\""
    started = time.monotonic()
    assert bash(proj, monkeypatch, big) is None
    assert time.monotonic() - started < 1.0
    assert evidence(proj) == []
    # Just over 64 KB: skipped too; just under: read.
    over = "sqlite3 data/a.sqlite \"SELECT 1 FROM members WHERE gender = 'Female'" \
           " -- " + "y" * (64 * 1024) + "\""
    assert bash(proj, monkeypatch, over) is None
    under = over[:60 * 1024] + "\""
    assert "[result/value-not-in-column]" in bash(proj, monkeypatch, under)


def test_long_literal_is_cut_in_the_message(proj, monkeypatch):
    value = "Q" * 300
    out = bash(proj, monkeypatch, "sqlite3 data/a.sqlite \"SELECT member_id "
               f"FROM members WHERE gender = '{value}'\"")
    assert "[result/value-not-in-column]" in out
    assert value not in out
    assert "'" + "Q" * 79 + "…'" in out
    assert len(out) < 1500


def test_at_most_five_queries_per_command(proj, monkeypatch):
    command = " ; ".join(
        f"sqlite3 data/a.sqlite \"SELECT 1 FROM members WHERE gender = 'Q{i}'\""
        for i in range(8))
    out = bash(proj, monkeypatch, command)
    assert out.count("[result/value-not-in-column]") == 5
    assert out.split("\n")[-1] == (
        "[TrueQuery] 3 more queries in this command weren't checked (the hook "
        "checks at most 5 per command): run the ones your answer uses on "
        "their own to have them checked.")
    assert len(evidence(proj)) == 5
    # Clean queries over the cap: nothing said, no line about the rest.
    command = " ; ".join(f"sqlite3 data/a.sqlite \"SELECT {i} AS n FROM members\""
                         for i in range(8))
    assert bash(proj, monkeypatch, command) is None


@pytest.mark.parametrize("sql", [
    "SELECT * FROM tracks WHERE country = 'Chile'",
    "SELECT track_id, name, elevation FROM tracks LIMIT 8",
    "SELECT t.name, t.elevation AS e FROM tracks t WHERE t.track_id < 5",
    # A subquery in FROM doesn't make a table's columns count.
    "SELECT t.*, s.n FROM (SELECT track_id, COUNT(*) AS n FROM tracks "
    "GROUP BY 1) s JOIN tracks t USING (track_id) ORDER BY s.n DESC",
    "SELECT t.elevation, s.n FROM tracks t JOIN (SELECT track_id, 1 AS n "
    "FROM tracks) s ON s.track_id = t.track_id",
])
def test_inline_passthrough_null_column_is_quiet(proj, monkeypatch, sql):
    assert bash(proj, monkeypatch, f'sqlite3 data/a.sqlite "{sql}"') is None
    (rec,) = evidence(proj)
    (check,) = [c for c in rec["checks"] if c["rule"] == "result/all-null-column"]
    assert check["status"] == "pass"
    assert check["metrics"]["passed_through"] == [
        "e" if " AS e " in sql else "elevation"]


@pytest.mark.parametrize("sql,column", [
    ("SELECT name, elevation FROM tracks ORDER BY elevation ASC LIMIT 5",
     "elevation"),
    ("SELECT name, elevation FROM tracks ORDER BY 2 LIMIT 5", "elevation"),
    ("SELECT AVG(elevation) AS avg_e FROM tracks WHERE country = 'Chile'",
     "avg_e"),
    ("SELECT name, elevation + 1 AS e FROM tracks", "e"),
    ("SELECT t.name, t.elevation AS e FROM tracks t ORDER BY t.elevation "
     "LIMIT 5", "e"),
    ("SELECT * FROM tracks ORDER BY elevation LIMIT 5", "elevation"),
    # Computed inside a CTE or a subquery: every column still counts.
    ("WITH x AS (SELECT AVG(elevation) AS a FROM tracks) SELECT a FROM x", "a"),
    ("SELECT a FROM (SELECT MAX(elevation) AS a FROM tracks) s", "a"),
    ("SELECT s.a, t.name FROM (SELECT track_id, MAX(elevation) AS a FROM "
     "tracks GROUP BY 1) s JOIN tracks t USING (track_id)", "a"),
    ("SELECT s.* FROM (SELECT MAX(elevation) AS a FROM tracks) s", "a"),
    ("SELECT * FROM (SELECT MAX(elevation) AS a FROM tracks) s", "a"),
    # Unaliased: the result column is named by the engine.
    ("SELECT AVG(elevation) FROM tracks WHERE country = 'Chile'",
     "AVG(elevation)"),
    ("SELECT country, MAX(elevation) FROM tracks GROUP BY 1",
     "MAX(elevation)"),
    # A subquery with an unnamed expression or a star inside: unsure.
    ("SELECT s.* FROM (SELECT track_id, MAX(elevation) FROM tracks "
     "GROUP BY 1) s", "MAX(elevation)"),
    ("SELECT a FROM (SELECT * FROM (SELECT MAX(elevation) AS a FROM "
     "tracks) i) s", "a"),
    ("SELECT s.* FROM (SELECT i.* FROM (SELECT MAX(elevation) AS a FROM "
     "tracks) i) s", "a"),
])
def test_inline_computed_or_sorted_null_column_is_said(proj, monkeypatch,
                                                       sql, column):
    out = bash(proj, monkeypatch, f'sqlite3 data/a.sqlite "{sql}"')
    assert (f"[TrueQuery] inline query [result/all-null-column] {column} is "
            "100% NULL") in out


def test_inline_partial_null_columns(proj, monkeypatch):
    out = bash(proj, monkeypatch, 'sqlite3 data/a.sqlite "SELECT elevation, '
               'elevation * 2 AS dbl FROM tracks"')
    assert "[result/all-null-column] dbl is 100% NULL across 12 rows" in out


def test_file_passthrough_null_column_still_said(proj, monkeypatch):
    (proj / "q.sql").write_text("SELECT * FROM tracks WHERE country = 'Chile'\n")
    out = bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
    assert "[TrueQuery] q.sql [result/all-null-column] elevation is" in out


# -- Stop on a never-run file ---------------------------------------------------
def test_stop_runs_never_run_file_clean(proj, monkeypatch):
    write(proj, monkeypatch, CLEAN)
    assert stop(proj, monkeypatch) == (None, None)
    entry = session(proj)["result_checks"]["q.sql"]
    assert entry["by"] == "hook" and entry["open_findings"] == []
    assert stop(proj, monkeypatch) == (None, None)


def test_stop_runs_never_run_file_finding(proj, monkeypatch):
    write(proj, monkeypatch, FEMALE)
    doc, text = stop(proj, monkeypatch)
    lines = text.split("\n")
    assert lines[0] == ("[TrueQuery] q.sql [result/value-not-in-column] no row "
                        "in members has gender = 'Female' (fix: "
                        + lines[0].split("(fix: ", 1)[1])
    assert "  values in members.gender: 'F' 20 · 'M' 20" in lines
    assert lines[-1].startswith("[TrueQuery] open result finding on q.sql "
                                "(attempt 1/3): result/value-not-in-column")
    assert "checked the result" not in text


def test_stop_time_cap_nudges(proj, monkeypatch):
    write(proj, monkeypatch, NULL_SHAPE)
    monkeypatch.setattr(HQ, "HOOK_TIME_CAP_MS", 0)
    doc, text = stop(proj, monkeypatch)
    assert text == ("[TrueQuery] q.sql wasn't run against the data this session: "
                    "run `truequery verify --query q.sql` before giving any "
                    "number from it.")
    assert "q.sql" not in session(proj)["result_checks"]


def test_stop_probe_cap_nudges_when_nothing_found(proj, monkeypatch):
    from truequery import resultcheck as RC
    write(proj, monkeypatch, CLEAN + " WHERE status = 'Active'")
    monkeypatch.setattr(RC, "MAX_PROBES", 0)
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (0,))
    doc, text = stop(proj, monkeypatch)
    # It ran: the nudge says a limit stopped some checks, not that it never ran.
    assert ("q.sql ran against the data, but a time or query limit, or a "
            "failed query, stopped some of its checks") in text
    assert "run `truequery verify --query q.sql`" in text
    (rec,) = evidence(proj)  # the partial run is still on record
    assert rec["probes"]["refused_budget"] > 0 and rec["attempt"] is None


def test_post_time_cap_is_silent(proj, monkeypatch):
    (proj / "q.sql").write_text(NULL_SHAPE)
    monkeypatch.setattr(HQ, "HOOK_TIME_CAP_MS", 0)
    assert bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql") is None


def test_stop_refused_by_gate_nudges_data_unchanged(proj, monkeypatch):
    before = members_count(proj)
    write(proj, monkeypatch, "DELETE FROM members")
    doc, text = stop(proj, monkeypatch)
    assert "q.sql wasn't run against the data" in text
    assert members_count(proj) == before
    assert evidence(proj) == []


def test_stop_duckdb_missing_nudges(proj, monkeypatch):
    from truequery import verify as V
    text = (proj / "DATA.md").read_text().replace(
        "default_connection: lite", "default_connection: duck")
    (proj / "DATA.md").write_text(text)
    monkeypatch.setattr(V, "duckdb_status", lambda: {"installed": False})
    write(proj, monkeypatch, NULL_SHAPE)
    doc, text = stop(proj, monkeypatch)
    assert "q.sql wasn't run against the data" in text


def test_stop_postgres_default_nudges(proj, monkeypatch):
    text = (proj / "DATA.md").read_text().replace(
        "default_connection: lite", "default_connection: pg")
    (proj / "DATA.md").write_text(text)
    write(proj, monkeypatch, NULL_SHAPE)
    doc, text = stop(proj, monkeypatch)
    assert "q.sql wasn't run against the data" in text
    assert evidence(proj) == []


def test_changed_file_is_rechecked(proj, monkeypatch):
    write(proj, monkeypatch, CLEAN)
    assert stop(proj, monkeypatch) == (None, None)
    write(proj, monkeypatch, NULL_SHAPE)
    doc, text = stop(proj, monkeypatch)
    assert "[TrueQuery] q.sql [result/empty-result]" in text
    assert "open result finding on q.sql (attempt 2/3)" in text


def test_continued_stop_never_runs_twice(proj, monkeypatch):
    write(proj, monkeypatch, NULL_SHAPE)
    calls = []
    real = HQ.run_check

    def counting(*a, **k):
        calls.append(1)
        return HQ.Outcome("not_run", reason="test")
    monkeypatch.setattr(HQ, "run_check", counting)
    stop(proj, monkeypatch)
    stop(proj, monkeypatch, continued=True)
    stop(proj, monkeypatch, continued=True)
    assert len(calls) == 1
    stop(proj, monkeypatch)  # a new turn may try again
    assert len(calls) == 2
    monkeypatch.setattr(HQ, "run_check", real)


# -- inline safety ----------------------------------------------------------------
@pytest.mark.parametrize("sql", [
    "DELETE FROM members", "UPDATE members SET gender = 'X'",
    "ATTACH DATABASE 'x.db' AS x",
    "SELECT 1 FROM members; DELETE FROM members",
    "DROP TABLE members",
])
def test_inline_never_runs_writes(proj, monkeypatch, sql):
    before = members_count(proj)
    assert bash(proj, monkeypatch, f'sqlite3 -readonly data/a.sqlite "{sql}"') is None
    assert members_count(proj) == before
    assert evidence(proj) == []
    assert not (proj / "x.db").exists()


def test_pii_values_never_shown(proj, monkeypatch):
    sql = "SELECT member_id FROM members WHERE email = 'Person1@example.org'"
    out = bash(proj, monkeypatch, f'sqlite3 data/a.sqlite "{sql}"')
    assert "[result/value-not-in-column]" in out
    assert "not shown (a contract marks it pii)" in out
    for value in EMAILS:
        assert value not in out


def test_no_values_in_files(proj, monkeypatch):
    write(proj, monkeypatch, FEMALE)
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
    bash(proj, monkeypatch, "sqlite3 data/a.sqlite \"SELECT member_id FROM "
                            "members WHERE gender = 'Female'\"")
    stop(proj, monkeypatch)
    from truequery import cli
    monkeypatch.chdir(proj)
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    cli.main(["review", "q.sql"])
    receipt = out.getvalue()
    for blob in ((proj / ".truequery" / "session.json").read_text(),
                 (proj / ".truequery" / "evidence.jsonl").read_text(), receipt):
        assert "'F'" not in blob and "Female" not in blob
        assert "person" not in blob.lower()


# -- offline, and the shim ------------------------------------------------------------
def test_offline_with_setting_on(proj, monkeypatch):
    def deny(*a, **k):
        raise AssertionError("network")
    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    before = set(sys.modules)
    write(proj, monkeypatch, NULL_SHAPE)
    assert "[result/empty-result]" in bash(
        proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
    assert stop(proj, monkeypatch)[1]
    assert bash(proj, monkeypatch, "psql -c 'SELECT 1'") is None
    # psycopg may be loaded already by the Postgres tests run earlier in
    # the same process: what matters is that this test loads none.
    assert not {m for m in set(sys.modules) - before
                if m == "psycopg" or m.startswith("psycopg.")}


@pytest.mark.skipif(os.name == "nt", reason="the shim is a POSIX shell script")
def test_shim_exits_early_without_sql(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    marker = tmp_path / "marker"
    for name in ("uv", "truequery"):
        (fake / name).write_text(f"#!/bin/sh\necho {name} >> '{marker}'\n"
                                 "exit 1\n")
        (fake / name).chmod(0o755)
    env = {"PATH": f"{fake}:/usr/bin:/bin", "HOME": str(tmp_path),
           "CLAUDE_PLUGIN_ROOT": str(REPO / "plugin")}

    on, off, lite, lite_off = (tmp_path / n for n in ("on", "off", "lite",
                                                     "lite-off"))
    for folder in (on, off, lite, lite_off):
        folder.mkdir()
    (on / "DATA.md").write_text("```tq-config\nhook_result_checks: true\n```\n")
    (off / "DATA.md").write_text("```tq-config\nstack: plain\n```\n")
    conn = "connections:\n  lite: {kind: sqlite, path: a.sqlite}\n"
    (lite / "DATA.md").write_text(f"```tq-config\n{conn}```\n")
    (lite_off / "DATA.md").write_text(
        f"```tq-config\n{conn}hook_result_checks: false\n```\n")

    def run(command, cwd=on):
        payload = json.dumps({"hook_event_name": "PostToolUse",
                              "tool_name": "Bash", "cwd": str(cwd),
                              "tool_input": {"command": command},
                              "tool_response": {"stdout": "x"}})
        subprocess.run(["sh", str(SHIM)], input=payload, text=True, env=env,
                       capture_output=True, timeout=30, check=True)
        found = marker.exists()
        if found:
            marker.unlink()
        return found
    assert run("ls -la && git status") is False
    assert run("python -c 'print(1)' 2>/dev/null") is False
    assert run("sqlite3 data/a.sqlite < q.sql") is True
    assert run("duckdb shop.duckdb -c 'SELECT 1'") is True
    assert run("cat > q.sql <<'EOF'\nSELECT 1\nEOF") is True
    # On by default where DATA.md declares SQLite; `false` there stops it
    # early. Only a line that starts with the key counts.
    assert run("sqlite3 a.sqlite < q.sql", lite) is True
    assert run("sqlite3 a.sqlite < q.sql", lite_off) is False

    def project(name, text, crlf=False):
        folder = tmp_path / name
        folder.mkdir()
        if crlf:
            text = text.replace("\n", "\r\n")
        (folder / "DATA.md").write_text(text)
        return folder
    block = "connections:\n  lite:\n    kind: sqlite\n    path: a.sqlite\n"
    cases = [
        (f"```tq-config\n{block}```\n", True),
        (f"```tq-config\n{block}```\n", True, True),  # CRLF
        ('```tq-config\nconnections: {"lite": {"kind": "sqlite", '
         '"path": "a.sqlite"}}\n```\n', True),
        (f"```tq-config\n{conn}# hook_result_checks: false (if slow)\n```\n",
         True),
        (f"Turn off with `hook_result_checks: false`.\n```tq-config\n{conn}"
         "```\n", True),
        (f"```tq-config\n{conn}hook_result_checks: False\n```\n", False),
        (f"```tq-config\n{conn}hook_result_checks: false\n```\n", False, True),
        # DuckDB isn't let through by default (the plugin's engine has no
        # DuckDB); an explicit true lets it through.
        ("```tq-config\nconnections:\n  d: {kind: duckdb, path: s.duckdb}\n"
         "```\n", False),
        ("```tq-config\nconnections:\n  d: {kind: duckdb, path: s.duckdb}\n"
         "hook_result_checks: true\n```\n", True),
        ("```tq-config\nconnections:\n  pg: {kind: postgres, dsn_env: X}\n"
         "```\n", False),
        ("We used sqlite once.\n```tq-config\nstack: plain\n```\n", False),
        # Only the first tq-config block counts, as in the checker, and the
        # key is case-sensitive.
        ("To turn it off:\n```yaml\nhook_result_checks: false\n```\n"
         f"```tq-config\n{conn}```\n", True),
        (f"```tq-config\n{conn}```\n```tq-config\nhook_result_checks: false\n"
         "```\n", True),
        (f"```tq-config\n{conn}HOOK_RESULT_CHECKS: false\n```\n", True),
        ("```tq-config\nconnections:\n  l: {kind : sqlite, path: a.sqlite}\n"
         "```\n", True),
        (f"```tq-config\n{conn}hook_result_checks: off\n```\n", False),
        ("```tq-config\nstack: plain\n```\nconnections:\n  l: {kind: sqlite}\n",
         False),
        ("no config block at all, kind: sqlite\n", False),
    ]
    for i, (text, want, *crlf) in enumerate(cases):
        got = run("sqlite3 a.sqlite < q.sql", project(f"c{i}", text, bool(crlf)))
        assert got is want, (i, text)
    # No SQLite or DuckDB declared, no setting: a query command stops early.
    assert run("sqlite3 data/a.sqlite < q.sql", off) is False
    assert run("duckdb shop.duckdb -c 'SELECT 1'", off) is False
    assert run("sqlite3 data/a.sqlite '.read q.sql' > out.txt", off) is True
    # In the user config instead: it goes on.
    (tmp_path / ".config" / "truequery").mkdir(parents=True)
    (tmp_path / ".config" / "truequery" / "config.yaml").write_text(
        "hook_result_checks: true\n")
    assert run("sqlite3 data/a.sqlite < q.sql", off) is True
    # `false` in the user config stops it where DATA.md doesn't set it;
    # DATA.md's own `true` still wins.
    (tmp_path / ".config" / "truequery" / "config.yaml").write_text(
        "hook_result_checks: false\n")
    assert run("sqlite3 a.sqlite < q.sql", lite) is False
    assert run("sqlite3 data/a.sqlite < q.sql", on) is True


@pytest.mark.parametrize("sql,columns,expected", [
    ("SELECT * REPLACE (disc * 2 AS disc) FROM orders", ["id", "disc"], None),
    ("SELECT o.* RENAME (disc AS d) FROM orders o", ["id", "d"], None),
    ("SELECT * EXCLUDE (disc) FROM orders", ["id"], set()),
    ("SELECT t.v FROM customers c JOIN LATERAL (SELECT SUM(o.disc) AS v "
     "FROM orders o WHERE o.cid = c.id) t ON TRUE", ["v"], None),
])
def test_computed_or_sorted_duckdb_shapes(sql, columns, expected):
    from truequery.hookquery import _computed_or_sorted
    assert _computed_or_sorted(sql, "duckdb", columns) == expected


# -- an inline empty result needs a named cause ---------------------------------
BOTH_GENDERS = "SELECT member_id FROM members WHERE gender = 'F' AND gender = 'M'"
NO_JOIN_MATCH = ("SELECT m.member_id FROM members m JOIN tracks t "
                 "ON t.track_id = m.member_id + 1000")


PROFILES = [
    "SELECT COUNT(*) FROM members WHERE email IS NULL",
    "SELECT COUNT(*) FROM visits WHERE amount < 0",
    "SELECT name FROM tracks WHERE country <> country",
    "SELECT name FROM tracks WHERE elevation IS NOT NULL",
]


@pytest.mark.parametrize("sql", [BOTH_GENDERS, NO_JOIN_MATCH, *PROFILES])
def test_inline_empty_without_a_cause_is_quiet(proj, monkeypatch, sql):
    """Each condition matches rows on its own, a join removes them, or the
    zero comes from a NULL test or a range: often what the agent was
    checking for, and nothing names a fix. (A never-filled column is still
    said by null-input-column where it is computed or sorted.)"""
    out = bash(proj, monkeypatch, f'sqlite3 data/a.sqlite "{sql}"')
    assert out is None or "[result/empty-result]" not in out
    (rec,) = evidence(proj)
    (empty,) = [c for c in rec["checks"] if c["rule"] == "result/empty-result"]
    assert empty["status"] == "not_applicable"
    assert empty["metrics"]["no_named_cause"] is True


@pytest.mark.parametrize("cond,shown", [
    ("country = 'Peru'", "WHERE `country = 'Peru'`"),
    ("country IN ('Peru', 'Fiji')", "WHERE `country IN ('Peru', 'Fiji')`"),
    ("country LIKE 'Per%'", "WHERE `country LIKE 'Per%'`"),
])
def test_inline_empty_with_a_cause_is_said(proj, monkeypatch, cond, shown):
    out = bash(proj, monkeypatch,
               f"sqlite3 data/a.sqlite \"SELECT name FROM tracks WHERE {cond}\"")
    assert "[result/empty-result]" in out
    assert f"{shown} matches 0 of 12 rows in tracks" in out


@pytest.mark.parametrize("sql", [BOTH_GENDERS, NO_JOIN_MATCH])
def test_file_empty_without_a_cause_is_still_said(proj, monkeypatch, sql):
    (proj / "q.sql").write_text(sql + "\n")
    out = bash(proj, monkeypatch, "sqlite3 data/a.sqlite < q.sql")
    assert out.startswith("[TrueQuery] q.sql [result/empty-result]")
