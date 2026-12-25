"""The test session never reaches the user's real home or cache.

Four facts tests call ``monkeypatch.undo()``; when the per-test home was set
with that same ``monkeypatch``, undo() put the real HOME back and every later
facts build in that test wrote into the user's ``~/.cache/truequery``.
"""
import os
import subprocess
import sys

import pytest

from truequery import settings

if sys.platform == "win32":
    REAL_HOME = None
else:
    import pwd
    REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir


def _not_real(path):
    return REAL_HOME is None or not os.path.realpath(path).startswith(
        os.path.realpath(REAL_HOME) + os.sep)


def test_monkeypatch_undo_keeps_the_test_home(monkeypatch):
    monkeypatch.setenv("SOMETHING", "x")
    monkeypatch.undo()
    assert _not_real(os.environ["HOME"])
    assert _not_real(os.environ["XDG_CACHE_HOME"])
    assert _not_real(str(settings.cache_base()))


@pytest.mark.skipif(REAL_HOME is None, reason="POSIX home lookup")
def test_a_child_with_the_inherited_environment_has_no_real_cache():
    out = subprocess.run(
        [sys.executable, "-c",
         "from truequery import settings; print(settings.cache_base())"],
        capture_output=True, text=True, check=True).stdout.strip()
    assert _not_real(out)
