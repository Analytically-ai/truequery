"""W3-4 at Stop: a measured key that doesn't hold now gets its own words.
Since the owner's split (round 5), a static `sql/count-star-after-left-join`
finding at Stop is the static rule, as on W2-7: the hook's result checks
never drop it."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys

import pytest

from test_w3_4_measured_keys import SRC, colour_project, measure, project  # noqa: F401

RULE = "sql/count-star-after-left-join"


def hook(root, event, session, harness="claude", **tool):
    payload = {"hook_event_name": event, "cwd": str(root), "session_id": session,
               **tool}
    proc = subprocess.run(
        [sys.executable, "-c",
         f"import sys; sys.path.insert(0, {SRC!r}); from truequery.cli import main; "
         f"sys.exit(main(['hook', '--harness', {harness!r}]))"],
        cwd=root, input=json.dumps(payload), capture_output=True, text=True,
        timeout=120)
    assert proc.returncode in (0, 2), proc.stderr
    return proc.stdout + proc.stderr


def session_with(root, rel, harness="claude"):
    """SessionStart, the agent writes `rel`, then Stop: Stop's text."""
    sid = f"w3-4-stop-{harness}-{rel.replace('/', '-')}"
    hook(root, "SessionStart", sid, harness)
    tool = ("Write" if harness != "muse" else "write")
    hook(root, "PostToolUse", sid, harness, tool_name=tool,
         tool_input={"file_path": str(root / rel)})
    return hook(root, "Stop", sid, harness)


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
@pytest.mark.parametrize("keys", ["database", "none", "measured"])
def test_stop_names_count_star_whatever_key_the_data_has(tmp_path, isolated_home,
                                                          harness, keys):
    """The owner's split (round 5): no key in the database or the facts
    file, and no count on the data, keeps COUNT(*) over an outer join
    quiet at Stop: as on W2-7, Stop names it (no declared key here)."""
    root = colour_project(tmp_path / "h", primary_key=keys == "database")
    if keys == "measured":
        measure(root)
    out = session_with(root, "share.sql", harness)
    assert RULE in out, out
    session = json.loads((root / ".truequery" / "session.json").read_text())
    assert "count_star_settled" not in session["result_checks"].get("share.sql", {})


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
def test_stop_keeps_count_star_joined_off_the_key(tmp_path, isolated_home, harness):
    root = colour_project(tmp_path / "h", primary_key=True)
    (root / "share.sql").write_text(
        "SELECT COUNT(*) AS n FROM heroes h LEFT JOIN colours c ON c.label = h.name\n",
        encoding="utf-8")
    out = session_with(root, "share.sql", harness)
    assert RULE in out, out


def test_stop_says_a_measured_key_wasnt_re_confirmed(tmp_path, isolated_home):
    root = project(tmp_path / "club")
    measure(root)
    con = sqlite3.connect(root / "data" / "club.sqlite")
    con.execute("INSERT INTO accounts SELECT * FROM accounts WHERE account_id = 1")
    con.commit()
    con.close()
    out = session_with(root, "q/wrong.sql")
    assert ("[TrueQuery] q/wrong.sql ran against the data, but the double-counting "
            "check needed a key measured by `truequery init --from-db --measure` "
            "that doesn't hold now, or couldn't be checked again, so it didn't run: "
            "`truequery verify --query q/wrong.sql` shows which key and why; tell "
            "the user (a key whose values repeat now can't be used; if the check "
            "couldn't run, measure again).") in out
    assert "declare the key in a contract" not in out
    assert "a time or query limit" not in out
