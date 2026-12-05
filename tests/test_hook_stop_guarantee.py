"""The end-of-turn guarantee of `hook_result_checks`.

Every `.sql` file that Stop nudges about in default mode ("wasn't run
against the data", "changed since its last verify") is, with the setting
on, either checked by the hook itself at its current text, or still named
in the Stop message: a finding, the cap line, or the same nudge. Nothing
default mode would have said about a file goes quiet unchecked, including
when a time cap, the query budget or the retry cap stops the check.

Each scenario builds one project state, copies it, and runs Stop on both
copies: one with the setting off, one with it on.
Fixture: tests/answercheck_fixture.py."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

import answercheck_fixture as F
from truequery import hook, hookquery as HQ

pytest.importorskip("duckdb")

CLEAN = "SELECT COUNT(*) AS n FROM members"
EMPTY = ("SELECT country FROM tracks WHERE elevation IS NOT NULL "
         "ORDER BY elevation DESC LIMIT 1")
FEMALE = ("SELECT SUM(CASE WHEN gender = 'Female' THEN 1 ELSE 0 END) AS w "
          "FROM members")
FAN = ("SELECT m.member_id, SUM(m.member_id) AS total FROM members m "
       "JOIN visits v ON v.member_id = m.member_id GROUP BY m.member_id")


class Args:
    harness, event, log_file, scope = "claude", "auto", None, "project"


def setting(root: Path, on: bool) -> None:
    text = (root / "DATA.md").read_text("utf-8")
    text = "\n".join(line for line in text.split("\n")
                     if not line.startswith("hook_result_checks:"))
    if on:
        text = text.replace("stack: plain\n",
                            "stack: plain\nhook_result_checks: true\n")
    (root / "DATA.md").write_text(text, "utf-8")


def event(root, monkeypatch, payload):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin",
                        lambda timeout=5.0: json.dumps(payload))
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(Args())
    monkeypatch.setattr(hook.sys, "stdout", hook.sys.__stdout__)
    text = out.getvalue()
    if not text.strip():
        return None
    doc = json.loads(text)
    return doc.get("reason") or (doc.get("hookSpecificOutput") or {}).get(
        "additionalContext")


def write(root, monkeypatch, rel, sql):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(sql + "\n", "utf-8")
    event(root, monkeypatch, {"hook_event_name": "PostToolUse",
                              "tool_name": "Write",
                              "tool_input": {"file_path": str(root / rel)}})


def stop(root, monkeypatch, continued=False):
    payload = {"hook_event_name": "Stop"}
    if continued:
        payload["stop_hook_active"] = True
    return event(root, monkeypatch, payload) or ""


def session(root) -> dict:
    path = root / ".truequery" / "session.json"
    return json.loads(path.read_text()) if path.exists() else {}


def nudged(text: str) -> set[str]:
    """The files default mode's Stop nudges about."""
    out = set()
    for line in text.split("\n"):
        for tail in (" wasn't run against the data this session",
                     " changed since its last `truequery verify --query`"):
            if line.startswith("[TrueQuery] ") and tail in line:
                out.add(line[len("[TrueQuery] "):line.index(tail)])
    return out


def checked_by_hook(root: Path, rel: str) -> bool:
    entry = (session(root).get("result_checks") or {}).get(rel)
    return (isinstance(entry, dict) and entry.get("by") == "hook"
            and entry.get("sql_sha256") == hook._file_sha(str(root), rel))


def named(text: str, rel: str) -> bool:
    return any(f" {rel} " in f" {line} " or f" {rel}:" in line
               for line in text.split("\n"))


# -- scenarios: (name, setup(root, monkeypatch), environment(monkeypatch)) ----
def verify_now(root, monkeypatch, rel):
    """A recorded `verify --query` on rel, as the agent would run it."""
    from contextlib import redirect_stderr, redirect_stdout
    from truequery import cli
    monkeypatch.chdir(root)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        cli.main(["verify", "--query", rel])


def files(*pairs):
    def setup(root, monkeypatch):
        for rel, sql in pairs:
            write(root, monkeypatch, rel, sql)
    return setup


def none(monkeypatch):
    pass


def time_cap(monkeypatch):
    monkeypatch.setattr(HQ, "HOOK_TIME_CAP_MS", 0)


def probe_cap(monkeypatch):
    from truequery import resultcheck as RC
    monkeypatch.setattr(RC, "MAX_PROBES", 0)
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (0,))


def cap_after_first(monkeypatch):
    """The event's time cap runs out after the first file's check."""
    real = HQ.run_check
    calls = []

    def run(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            k["deadline"] = HQ.Deadline(cap_ms=0)
        return real(*a, **k)
    monkeypatch.setattr(HQ, "run_check", run)


def no_duckdb(monkeypatch):
    from truequery import verify as V
    monkeypatch.setattr(V, "duckdb_status", lambda: {"installed": False})


def crash(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("test")
    monkeypatch.setattr(HQ, "_run_check", boom)


def default_conn(name):
    def setup(root, monkeypatch):
        text = (root / "DATA.md").read_text().replace(
            "default_connection: lite", f"default_connection: {name}")
        (root / "DATA.md").write_text(text)
        write(root, monkeypatch, "q.sql", EMPTY)
    return setup


def stale_after_verify(root, monkeypatch):
    write(root, monkeypatch, "q.sql", CLEAN)
    verify_now(root, monkeypatch, "q.sql")
    write(root, monkeypatch, "q.sql", FEMALE)


def stale_clean(root, monkeypatch):
    write(root, monkeypatch, "q.sql", FEMALE)
    verify_now(root, monkeypatch, "q.sql")
    write(root, monkeypatch, "q.sql", CLEAN)


def at_retry_cap_then_changed(root, monkeypatch):
    write(root, monkeypatch, "q.sql", FEMALE)
    for _ in range(4):
        verify_now(root, monkeypatch, "q.sql")
    write(root, monkeypatch, "q.sql", FEMALE + " WHERE member_id > 0")


SCENARIOS = [
    ("clean", files(("q.sql", CLEAN)), none),
    ("finding", files(("q.sql", FEMALE)), none),
    ("empty result", files(("q.sql", EMPTY)), none),
    ("fan-out", files(("q.sql", FAN)), none),
    ("several files", files(("a.sql", CLEAN), ("sub/b.sql", FEMALE),
                            ("c.sql", EMPTY)), none),
    ("write query", files(("q.sql", "DELETE FROM members")), none),
    ("two statements", files(("q.sql", CLEAN + ";\n" + CLEAN)), none),
    ("syntax error", files(("q.sql", "SELEC nope FROM")), none),
    ("unknown column", files(("q.sql", "SELECT nope FROM members")), none),
    ("empty file", files(("q.sql", "")), none),
    ("comment only", files(("q.sql", "-- todo")), none),
    ("jinja", files(("q.sql", "SELECT * FROM {{ ref('members') }}")), none),
    ("time cap", files(("q.sql", EMPTY)), time_cap),
    ("time cap, clean", files(("q.sql", CLEAN)), time_cap),
    ("probe budget", files(("q.sql", CLEAN + " WHERE gender = 'Q'")),
     probe_cap),
    ("cap after first file", files(("a.sql", CLEAN), ("b.sql", FEMALE),
                                   ("c.sql", CLEAN)), cap_after_first),
    ("duckdb missing", default_conn("duck"), no_duckdb),
    ("postgres default", default_conn("pg"), none),
    ("internal error", files(("q.sql", CLEAN)), crash),
    ("changed after verify", stale_after_verify, none),
    ("changed to clean after verify", stale_clean, none),
    ("retry cap, then changed", at_retry_cap_then_changed, none),
]


@pytest.mark.parametrize("name,setup,environment", SCENARIOS,
                         ids=[s[0] for s in SCENARIOS])
def test_hook_mode_checks_or_says_every_file_default_nudges(
        tmp_path, monkeypatch, name, setup, environment):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("TRUEQUERY_PLUGIN_VERSION", raising=False)
    base = F.make(tmp_path / "base")
    setting(base, False)
    setup(base, monkeypatch)
    off, on = tmp_path / "off", tmp_path / "on"
    shutil.copytree(base, off)
    shutil.copytree(base, on)
    setting(on, True)
    environment(monkeypatch)
    default_text = stop(off, monkeypatch)
    hook_text = stop(on, monkeypatch)
    want = nudged(default_text)
    assert want or name in NOTHING_TO_NUDGE, (name, default_text)
    if setup in (stale_after_verify, stale_clean, at_retry_cap_then_changed):
        assert "changed since its last" in default_text, default_text
    for rel in sorted(want):
        assert checked_by_hook(on, rel) or named(hook_text, rel), (
            f"{name}: default mode nudges about {rel}, but with the setting "
            f"on it was neither checked at its current text nor named.\n"
            f"default: {default_text!r}\nhook: {hook_text!r}")
    # A second Stop in the same turn chain never drops a file silently.
    again = stop(on, monkeypatch, continued=True)
    for rel in sorted(want):
        assert checked_by_hook(on, rel) or named(hook_text, rel) \
            or named(again, rel), (name, rel)


# Scenarios where default mode itself says nothing (nothing to guarantee).
NOTHING_TO_NUDGE: set[str] = set()
