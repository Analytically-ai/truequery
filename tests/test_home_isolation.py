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


def _real_homes_and_caches():
    """The user's real homes, and the real cache folders under them.

    A temp folder may sit inside the real home (on Windows it is under
    %USERPROFILE%), so "under the real home" isn't the test: the real home
    itself and its real cache folders are.
    """
    before = getattr(conftest, "_SESSION", {}).get("before", {})
    homes = {before[k] for k in ("HOME", "USERPROFILE") if before.get(k)}
    if sys.platform != "win32":
        import pwd
        homes.add(pwd.getpwuid(os.getuid()).pw_dir)
    homes = {os.path.realpath(h) for h in homes}
    caches = {os.path.join(h, ".cache") for h in homes}
    if before.get("XDG_CACHE_HOME"):
        caches.add(os.path.realpath(before["XDG_CACHE_HOME"]))
    return homes, caches


def _is_real(path):
    path = os.path.realpath(str(path))
    homes, caches = _real_homes_and_caches()
    return path in homes or any(
        path == c or path.startswith(c + os.sep) for c in caches)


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
