import os
import signal
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugin", "engine", "src"))


import pytest


_HOME_VARS = ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME")
_SESSION = {}


def _point_home_at(env, home):
    env["HOME"] = env["USERPROFILE"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_CACHE_HOME"] = str(home / ".cache")


def pytest_configure(config):
    """The whole test session, collection and child processes included, gets
    a home folder of its own, so nothing reaches the developer's real
    ~/.claude, user config or user cache (facts stores, session markers),
    even where a test undoes its own environment changes."""
    import pathlib
    import tempfile
    _SESSION["before"] = {k: os.environ.get(k) for k in _HOME_VARS}
    _SESSION["home"] = pathlib.Path(tempfile.mkdtemp(prefix="truequery-tests-home-"))
    _point_home_at(os.environ, _SESSION["home"])


def pytest_unconfigure(config):
    import shutil
    for k, v in _SESSION.pop("before", {}).items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    home = _SESSION.pop("home", None)
    if home is not None:
        shutil.rmtree(home, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory):
    """Each test also gets a fresh home folder. Its own MonkeyPatch, so a test
    that calls `monkeypatch.undo()` can't put the real home back."""
    home = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as mp:
        for k, v in (("HOME", home), ("USERPROFILE", home),
                     ("XDG_CONFIG_HOME", home / ".config"),
                     ("XDG_CACHE_HOME", home / ".cache")):
            mp.setenv(k, str(v))
        yield home


@pytest.fixture
def ctrl_c():
    """A run started in the background ignores Ctrl-C: not in these tests."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)
