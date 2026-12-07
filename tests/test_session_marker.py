"""A per-session marker outside the project, so a session record that goes
missing is said ("baseline missing") instead of going silent.

The baselines (contracts, metrics, ignores and the user's config) live in
the project's .truequery/session.json, which the agent can write. When a
session takes them, the hook also writes a marker in the user's cache
folder ($XDG_CACHE_HOME/truequery/sessions/, else ~/.cache/...): the
session id, a hash of the project's path and the time, never config text
or values."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from test_user_config_changed import (SECRET_FN, SECRET_FOLDER, changed_lines,
                                      edit, mcp_call, review,
                                      session, session_start, shop, stop,
                                      verify, write_config)
from truequery import hook
from truequery import report as RP

__all__ = ["shop"]   # the fixture, imported for this module's tests

MISSING = RP.record_line("missing")
OLDER = RP.record_line("older")
STOP_MISSING = ("[TrueQuery] .truequery/session.json, which TrueQuery wrote "
                "earlier in this session, is missing or emptied, so changes "
                "to the user's TrueQuery config can't be checked, and changes "
                "to contracts, metrics and ignores only against git's last "
                "commit, if any. Tell the user and ask them to check any such "
                "changes themselves; never change .truequery/session.json "
                "yourself.")


def marker_dir() -> Path:
    return Path(os.environ["XDG_CACHE_HOME"]) / "truequery" / "sessions"


def markers() -> list[Path]:
    folder = marker_dir()
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def record(root) -> Path:
    return root / ".truequery" / "session.json"


# -- the marker ----------------------------------------------------------------------
def test_session_start_writes_a_marker_without_values(shop, monkeypatch):
    write_config({"allow_write_role": {SECRET_FOLDER: ["lite"]},
                  "mysql_functions": [SECRET_FN]})
    session_start(shop, monkeypatch)
    (path,) = markers()
    data = json.loads(path.read_text())
    assert set(data) == {"version", "session_id", "project", "written"}
    assert data["session_id"] == "s1"
    assert data["project"] == hook._project_hash(str(shop))
    assert path.name == data["project"][:32] + ".json"
    text = path.read_text()
    for value in (SECRET_FOLDER, "secret-folder", SECRET_FN, str(shop),
                  "allow_write_role", "lite"):
        assert value not in text


def test_the_first_hook_event_writes_it_without_session_start(shop,
                                                             monkeypatch):
    edit(shop, monkeypatch, shop / "models" / "q.sql")
    (path,) = markers()
    assert json.loads(path.read_text())["session_id"] == "s1"


def test_a_new_session_rewrites_it(shop, monkeypatch):
    session_start(shop, monkeypatch)
    session_start(shop, monkeypatch, sid="s2")
    (path,) = markers()
    assert json.loads(path.read_text())["session_id"] == "s2"


def test_a_linked_cache_folder_is_refused(shop, monkeypatch, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    cache = Path(os.environ["XDG_CACHE_HOME"])
    cache.mkdir(parents=True, exist_ok=True)
    try:
        (cache / "truequery").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    session_start(shop, monkeypatch)
    assert list(elsewhere.rglob("*")) == []
    # no marker: a record that goes missing stays silent, as before
    record(shop).unlink()
    assert "session record" not in review(shop, monkeypatch)[1]


def test_a_linked_marker_is_never_read_or_written_through(shop, monkeypatch,
                                                          tmp_path):
    session_start(shop, monkeypatch)
    (path,) = markers()
    target = tmp_path / "target.json"
    target.write_text(path.read_text())
    path.unlink()
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("no symlinks here")
    assert hook.read_marker(str(shop)) is None
    session_start(shop, monkeypatch, sid="s9")
    assert json.loads(target.read_text())["session_id"] == "s1"   # unchanged
    assert path.is_symlink()   # refused: left as it is, never written through
    assert hook.read_marker(str(shop)) is None


def test_old_markers_are_pruned_and_ignored(shop, monkeypatch):
    folder = marker_dir()
    folder.mkdir(parents=True)
    old = folder / ("a" * 32 + ".json")
    old.write_text("{}")
    other = folder / "notes.txt"
    other.write_text("keep")
    stale = time.time() - 8 * 24 * 3600
    os.utime(old, (stale, stale))
    os.utime(other, (stale, stale))
    session_start(shop, monkeypatch)
    assert not old.exists() and other.exists()
    (mine,) = markers()
    os.utime(mine, (stale, stale))
    assert hook.read_marker(str(shop)) is None
    assert hook.prune_markers() == 1 and markers() == []


# -- baseline missing ----------------------------------------------------------------
def test_deleted_record_is_said(shop, monkeypatch):
    write_config({"rules": {}})
    session_start(shop, monkeypatch)
    record(shop).unlink()
    write_config({"rules": {}, "allow_write_role": {str(shop): ["lite"]}})
    out = review(shop, monkeypatch)[1]
    assert MISSING in out and "your config (" not in out
    out = verify(shop, monkeypatch)[1]
    assert MISSING in out
    out = stop(shop, monkeypatch)
    assert STOP_MISSING in out
    assert STOP_MISSING not in stop(shop, monkeypatch)        # said once
    # never taken again in silence: the record stays without a baseline
    assert session(shop)["user_config_base"] is None
    assert MISSING in review(shop, monkeypatch)[1]


@pytest.mark.parametrize("damage", ["{}", "null-user", "null-declared"])
def test_emptied_record_is_said(shop, monkeypatch, damage):
    session_start(shop, monkeypatch)
    if damage == "{}":
        record(shop).write_text("{}")
    else:
        data = session(shop)
        data["user_config_base" if damage == "null-user"
             else "declared_base"] = None
        record(shop).write_text(json.dumps(data))
    assert changed_lines(review(shop, monkeypatch)[1]) == []
    assert MISSING in review(shop, monkeypatch)[1]
    assert STOP_MISSING in stop(shop, monkeypatch)


def test_no_marker_stays_silent(shop, monkeypatch):
    session_start(shop, monkeypatch)
    for path in markers():
        path.unlink()
    record(shop).unlink()
    assert "session record" not in review(shop, monkeypatch)[1]
    assert "session record" not in verify(shop, monkeypatch)[1]


def test_terminal_and_ci_stay_silent(shop, monkeypatch):
    """No hook ever ran: no marker, no baseline, nothing said."""
    assert "session record" not in review(shop, monkeypatch)[1]
    assert "session record" not in verify(shop, monkeypatch)[1]
    assert markers() == []


def test_a_new_session_takes_new_baselines(shop, monkeypatch):
    """A new session id (no SessionStart, as in Muse) isn't "missing":
    it takes its own baselines and rewrites the marker."""
    session_start(shop, monkeypatch)
    record(shop).unlink()
    edit(shop, monkeypatch, shop / "models" / "q.sql", sid="s2")
    assert isinstance(session(shop)["user_config_base"], dict)
    assert "session record" not in review(shop, monkeypatch)[1]


def test_review_json_says_it(shop, monkeypatch):
    session_start(shop, monkeypatch)
    record(shop).unlink()
    doc = json.loads(review(shop, monkeypatch, "--json")[1])
    assert doc["receipt"]["session_record"] == "missing"


def test_mcp_first_line_says_it(shop, monkeypatch):
    session_start(shop, monkeypatch)
    record(shop).unlink()
    for name, args in (("truequery_verify_query", {"path": "models/q.sql"}),
                       ("truequery_review", {"paths": ["models/q.sql"]})):
        first = mcp_call(shop, name, args).splitlines()[0]
        assert ("; the session record is missing or out of date, so changes "
                "can't be checked (see Changed below): tell the user"
                ) in first, first


def test_mcp_clauses_combine():
    from truequery import mcp_server
    out = ("Changed      during the last agent session: contracts/a.yaml "
           "(declarations and waivers: confirm with the owner)\n" + MISSING)
    assert mcp_server._changed_warning(out) == (
        "; contracts, metrics or ignores changed; the session record is "
        "missing or out of date, so changes can't be checked (see Changed "
        "below): tell the user")


def test_exit_codes_unchanged(shop, monkeypatch):
    session_start(shop, monkeypatch)
    before = (verify(shop, monkeypatch)[0], review(shop, monkeypatch)[0])
    record(shop).unlink()
    after = (verify(shop, monkeypatch)[0], review(shop, monkeypatch)[0])
    assert before == after


# -- the plugin's shim: SessionStart only where DATA.md is ----------------------------
SHIM = Path(__file__).resolve().parents[1] / "plugin" / "scripts" / "tq-hook.sh"


@pytest.mark.skipif(shutil.which("sh") is None or os.name == "nt",
                    reason="needs a POSIX sh")
@pytest.mark.parametrize("has_data_md", [False, True])
def test_shim_skips_session_start_without_data_md(tmp_path, has_data_md):
    project = tmp_path / "proj"
    project.mkdir()
    if has_data_md:
        (project / "DATA.md").write_text("# p\n")
    fake_root = tmp_path / "plugin"     # no engine of its own
    (fake_root / ".claude-plugin").mkdir(parents=True)
    bin_dir = tmp_path / "bin"          # a `truequery` that leaves a stamp
    bin_dir.mkdir()
    stamp = tmp_path / "ran"
    fake = bin_dir / "truequery"
    fake.write_text(f"#!/bin/sh\ncat >/dev/null\necho ran > '{stamp}'\n")
    fake.chmod(0o755)
    # a nested "cwd" later in the payload must not be the one read
    payload = json.dumps({"session_id": "x", "cwd": str(project),
                          "hook_event_name": "SessionStart",
                          "source": "startup",
                          "extra": {"cwd": str(tmp_path / "elsewhere")}})
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
           "CLAUDE_PLUGIN_ROOT": str(fake_root)}
    out = subprocess.run(["sh", str(SHIM)], input=payload, env=env,
                         capture_output=True, text=True, timeout=30).stdout
    assert out == ""                     # SessionStart never prints
    assert stamp.exists() is has_data_md   # went on only with DATA.md


@pytest.mark.skipif(shutil.which("sh") is None or os.name == "nt",
                    reason="needs a POSIX sh")
def test_shim_session_start_is_silent_without_a_checker(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "DATA.md").write_text("# p\n")
    fake_root = tmp_path / "plugin"
    (fake_root / ".claude-plugin").mkdir(parents=True)
    payload = json.dumps({"session_id": "x", "cwd": str(project),
                          "hook_event_name": "SessionStart"})
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home"),
           "CLAUDE_PLUGIN_ROOT": str(fake_root)}
    run = subprocess.run(["sh", str(SHIM)], input=payload, env=env,
                         capture_output=True, text=True, timeout=30)
    assert run.stdout == "" and run.returncode == 0
    stop = json.dumps({"session_id": "x", "cwd": str(project),
                       "hook_event_name": "Stop"})
    out = subprocess.run(["sh", str(SHIM)], input=stop, env=env,
                         capture_output=True, text=True, timeout=30).stdout
    assert "[TrueQuery] the checker is not installed" in out   # said later


# -- review round 3 ------------------------------------------------------------------
def drop_like_0_3_2(root):
    """What an older TrueQuery's save does: rewrite session.json with only
    the fields it knows (no baselines of the user config, no writer)."""
    data = session(root)
    data.pop("user_config_base")
    data.pop("pending_notes", None)
    data.pop("writer")
    record(root).write_text(json.dumps(data))


def test_an_older_truequery_rewriting_the_record_is_said_once(shop,
                                                             monkeypatch):
    from truequery import __version__
    write_config({"rules": {}})
    session_start(shop, monkeypatch)
    drop_like_0_3_2(shop)
    assert OLDER in review(shop, monkeypatch)[1]
    assert __version__ in OLDER and "missing or emptied" not in OLDER
    out = stop(shop, monkeypatch)
    assert ("[TrueQuery] .truequery/session.json was rewritten without "
            "TrueQuery's own stamp and lost its record of the user's "
            "TrueQuery config (an older TrueQuery does this") in out
    assert __version__ in out
    assert MISSING.split("Changed      ")[1][:20] not in out
    # a new record starts: receipts quiet, later changes named again
    assert isinstance(session(shop)["user_config_base"], dict)
    assert "session record" not in review(shop, monkeypatch)[1]
    write_config({"rules": {}, "mysql_functions": ["f"]})
    out = stop(shop, monkeypatch)
    assert "older TrueQuery" not in out and "mysql_functions (added)" in out


def test_older_record_at_the_first_post_event_is_said_there(shop,
                                                            monkeypatch):
    session_start(shop, monkeypatch)
    drop_like_0_3_2(shop)
    out = edit(shop, monkeypatch, shop / "models" / "q.sql")
    assert "rewritten without TrueQuery's own stamp" in out
    assert "own stamp" not in stop(shop, monkeypatch)       # said once


def test_a_new_sessions_own_record_is_not_missing(shop, monkeypatch):
    """No SessionStart (Muse): the new session's first step is a
    `verify --query`, which writes a record with the new id and no
    baselines yet; the old marker mustn't make that "missing"."""
    session_start(shop, monkeypatch)
    monkeypatch.setenv("MUSE_SESSION_ID", "s2")
    verify(shop, monkeypatch)
    assert session(shop)["session_id"] == "s2"
    assert "session record" not in verify(shop, monkeypatch)[1]
    assert "session record" not in review(shop, monkeypatch)[1]


def test_no_session_id_never_says_missing(shop, monkeypatch):
    hook_event_no_id = {"hook_event_name": "SessionStart", "cwd": str(shop)}
    from test_user_config_changed import Args
    import io
    monkeypatch.setattr(hook, "read_stdin",
                        lambda timeout=5.0: json.dumps(hook_event_no_id))
    monkeypatch.setattr(hook.sys, "stdout", io.StringIO())
    hook.main(Args())
    assert json.loads(markers()[0].read_text())["session_id"] is None
    record(shop).unlink()
    assert "session record" not in review(shop, monkeypatch)[1]


def test_no_marker_when_the_record_cant_be_written(shop, monkeypatch,
                                                   tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        (shop / ".truequery").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    session_start(shop, monkeypatch)
    assert markers() == [] and list(elsewhere.iterdir()) == []
    assert "session record" not in stop(shop, monkeypatch)
    assert "session record" not in review(shop, monkeypatch)[1]


def test_a_relative_cache_folder_is_never_used(shop, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", "relative-cache")
    session_start(shop, monkeypatch)
    assert not (shop / "relative-cache").exists()
    assert not Path("relative-cache").exists()
    # ~/.cache (the test's home) is used instead
    home_cache = Path(os.environ["HOME"]) / ".cache" / "truequery" / "sessions"
    assert len(list(home_cache.glob("*.json"))) == 1


def test_verify_json_carries_both(shop, monkeypatch):
    write_config({"rules": {}})
    session_start(shop, monkeypatch)
    write_config({"rules": {}, "mysql_functions": [SECRET_FN]})
    code, out, _ = run_json(shop, monkeypatch)
    doc = json.loads(out)
    assert doc["user_config_changed"] == {
        "how": "changed", "settings": [["mysql_functions", "added"]],
        "sets": []}
    assert "session_record" not in doc and SECRET_FN not in out
    record(shop).unlink()
    doc = json.loads(run_json(shop, monkeypatch)[1])
    assert doc["session_record"] == "missing"


def run_json(root, monkeypatch):
    from resultcheck_shop import run_cli
    return run_cli(["verify", "--query", "models/q.sql", "--json"],
                   monkeypatch, root)


@pytest.mark.skipif(not (os.listdir in os.supports_fd
                         and os.stat in os.supports_dir_fd),
                    reason="no dir_fd support here")
def test_prune_works_relative_to_the_opened_folder(shop, monkeypatch):
    folder = marker_dir()
    folder.mkdir(parents=True)
    old = folder / ("b" * 32 + ".json")
    old.write_text("{}")
    stale = time.time() - 8 * 24 * 3600
    os.utime(old, (stale, stale))
    real_listdir = os.listdir

    def by_fd_only(target="."):
        if not isinstance(target, int):
            raise AssertionError("listed by path, not through the folder fd")
        return real_listdir(target)
    monkeypatch.setattr(os, "listdir", by_fd_only)
    monkeypatch.setattr(os, "supports_fd", os.supports_fd | {by_fd_only})
    assert hook.prune_markers() == 1 and not old.exists()
