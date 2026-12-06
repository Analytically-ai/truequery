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

MISSING = RP.RECORD_MISSING_LINE
STOP_MISSING = ("[TrueQuery] the session record for this project "
                "(.truequery/session.json) is missing or emptied (it was "
                "written when the session started), so changes to the user's "
                "TrueQuery config and to contracts, metrics and ignores can't "
                "be checked. Tell the user and ask them to check any such "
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
    assert doc["receipt"]["session_record_missing"] is True


def test_mcp_first_line_says_it(shop, monkeypatch):
    session_start(shop, monkeypatch)
    record(shop).unlink()
    for name, args in (("truequery_verify_query", {"path": "models/q.sql"}),
                       ("truequery_review", {"paths": ["models/q.sql"]})):
        first = mcp_call(shop, name, args).splitlines()[0]
        assert ("; the session record is missing, so changes can't be "
                "checked (see Changed below): tell the user") in first, first


def test_mcp_clauses_combine():
    from truequery import mcp_server
    out = ("Changed      during the last agent session: contracts/a.yaml "
           "(declarations and waivers: confirm with the owner)\n" + MISSING)
    assert mcp_server._changed_warning(out) == (
        "; contracts, metrics or ignores changed; the session record is "
        "missing, so changes can't be checked (see Changed below): tell the "
        "user")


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
    fake_root = tmp_path / "plugin"     # no engine: the shim's last line
    (fake_root / ".claude-plugin").mkdir(parents=True)
    payload = json.dumps({"session_id": "x", "cwd": str(project),
                          "hook_event_name": "SessionStart",
                          "source": "startup"})
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home"),
           "CLAUDE_PLUGIN_ROOT": str(fake_root)}
    out = subprocess.run(["sh", str(SHIM)], input=payload, env=env,
                         capture_output=True, text=True, timeout=30).stdout
    if has_data_md:
        assert "[TrueQuery]" in out      # went on to start the checker
    else:
        assert out == ""                 # stopped before any Python
