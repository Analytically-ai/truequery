"""W3-4 fix round 1, the hook's half: at Stop, a static
`sql/count-star-after-left-join` finding is dropped when the hook's own
result check of the same text found every LEFT JOIN it flags matched on a
key of the joined table (as `verify --query` replaces it), and a measured
key that doesn't hold now gets its own words at Stop."""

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
def test_stop_drops_count_star_settled_by_the_databases_key(tmp_path, isolated_home,
                                                            harness):
    root = colour_project(tmp_path / "h", primary_key=True)
    out = session_with(root, "share.sql", harness)
    assert RULE not in out, out
    session = json.loads((root / ".truequery" / "session.json").read_text())
    assert session["result_checks"]["share.sql"]["count_star_settled"] is True


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
def test_stop_keeps_count_star_the_data_doesnt_settle(tmp_path, isolated_home, harness):
    """Fix round 4: no key is needed, the data decides. Joined off the
    key (one colour row per label, but heroes don't repeat their names),
    Stop still names the finding."""
    root = colour_project(tmp_path / "h", primary_key=False)
    (root / "share.sql").write_text(
        "SELECT COUNT(*) AS n FROM heroes h LEFT JOIN colours c ON c.label = h.name\n",
        encoding="utf-8")
    out = session_with(root, "share.sql", harness)
    assert RULE in out, out
    session = json.loads((root / ".truequery" / "session.json").read_text())
    assert "count_star_settled" not in session["result_checks"].get("share.sql", {})


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
def test_stop_drops_count_star_the_data_settles_without_a_key(tmp_path, isolated_home,
                                                              harness):
    root = colour_project(tmp_path / "h", primary_key=False)
    out = session_with(root, "share.sql", harness)
    assert RULE not in out, out
    session = json.loads((root / ".truequery" / "session.json").read_text())
    assert session["result_checks"]["share.sql"]["count_star_settled"] is True


def test_stop_drops_count_star_settled_by_a_measured_key(tmp_path, isolated_home):
    root = colour_project(tmp_path / "h", primary_key=False)
    measure(root)
    assert RULE not in session_with(root, "share.sql")


def test_a_changed_text_brings_the_finding_back(tmp_path, isolated_home):
    """The settled mark is for the text that was checked: once the file
    changes, Stop checks it again (here: still settled), and a text joined
    off the key is flagged."""
    root = colour_project(tmp_path / "h", primary_key=True)
    assert RULE not in session_with(root, "share.sql")
    (root / "share.sql").write_text(
        "SELECT COUNT(*) AS n FROM heroes h LEFT JOIN colours c "
        "ON c.label = h.name\n", encoding="utf-8")
    sid = "w3-4-stop-claude-share.sql"
    hook(root, "PostToolUse", sid, tool_name="Write",
         tool_input={"file_path": str(root / "share.sql")})
    assert RULE in hook(root, "Stop", sid)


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
