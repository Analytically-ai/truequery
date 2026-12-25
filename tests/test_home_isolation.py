"""The test session never reaches the user's real home or cache.

Four facts tests call ``monkeypatch.undo()``; when the per-test home was set
with that same ``monkeypatch``, undo() put the real HOME back and every later
facts build in that test wrote into the user's ``~/.cache/truequery``.
"""
import os
import subprocess
import sys

import conftest
from truequery import settings


def _real_places():
    """The user's real home and cache, as they were before the session."""
    before = getattr(conftest, "_SESSION", {}).get("before", {})
    places = set()
    for key in ("HOME", "USERPROFILE"):
        if before.get(key):
            places.add(os.path.realpath(before[key]))
    if before.get("XDG_CACHE_HOME"):
        places.add(os.path.realpath(before["XDG_CACHE_HOME"]))
    if sys.platform != "win32":
        import pwd
        places.add(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))
    return places


def _is_real(path):
    path = os.path.realpath(str(path))
    return any(path == p or path.startswith(p + os.sep) for p in _real_places())


def test_monkeypatch_undo_keeps_the_test_home(monkeypatch):
    monkeypatch.setenv("SOMETHING", "x")
    monkeypatch.undo()
    assert not _is_real(os.environ["HOME"])
    assert not _is_real(os.environ.get("XDG_CACHE_HOME", os.environ["HOME"]))
    assert not _is_real(settings.cache_base())


def test_a_child_started_after_undo_has_no_real_cache(monkeypatch):
    monkeypatch.undo()
    out = subprocess.run(
        [sys.executable, "-c",
         "from truequery import settings; print(settings.cache_base())"],
        capture_output=True, text=True, check=True).stdout.strip()
    assert not _is_real(out)
