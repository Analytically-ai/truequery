"""Which folder the hook shim takes from the hook event.

Before it starts the checker, the shim reads the event's `"cwd"` to look
for DATA.md (SessionStart, and shell commands that run sqlite3 or
duckdb). It takes the first top-level `"cwd"`, only from the part of the
event before `"tool_input"` and `"tool_response"` (what a tool was given
or printed can hold a `"cwd"` of its own), and only an absolute path. A
cwd it can't read (none, relative, with an escape) lets the hook go on to
the checker, as before; a folder without a DATA.md that is a file stops
it there.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "plugin"
SHIM = PLUGIN / "scripts" / "tq-hook.sh"
POSIX = sys.platform != "win32" and shutil.which("sh") is not None
pytestmark = pytest.mark.skipif(not POSIX, reason="sh scripts")

SQLITE_DATA_MD = ("# Data\n\n```tq-config\nconnections:\n"
                  "  shop: {kind: sqlite, path: shop.db}\n```\n")


@pytest.fixture
def setup(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text("""#!/bin/sh
case "$1 $2" in "python find") echo /opt/fake/python3.12; exit 0 ;; esac
case " $* " in *" import truequery"*) exit 0 ;; esac
cat >/dev/null
echo ENGINE
""", encoding="utf-8")
    uv.chmod(0o755)
    data = tmp_path / "with-data"
    data.mkdir()
    (data / "DATA.md").write_text(SQLITE_DATA_MD, encoding="utf-8")
    plain = tmp_path / "plain"
    plain.mkdir()
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path),
           "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "XDG_CONFIG_HOME": str(tmp_path / "config"),
           "CLAUDE_PLUGIN_ROOT": str(PLUGIN)}
    return tmp_path, data, plain, env


def shim(env: dict, event: str, cwd: Path) -> str:
    done = subprocess.run(["sh", str(SHIM)], input=event, cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


def bash_event(*parts: str) -> str:
    """A shell-command event, its fields given as JSON text in order."""
    return "{" + ",".join(['"hook_event_name":"PostToolUse"',
                           '"tool_name":"Bash"', *parts]) + "}"


def cwd(path) -> str:
    return '"cwd":' + json.dumps(str(path))


SQL = '"tool_input":{"command":"sqlite3 shop.db \\"SELECT 1\\""}'


def test_a_cwd_in_the_tool_response_does_not_win(setup):
    tmp, data, plain, env = setup
    event = bash_event(cwd(data), SQL, '"tool_response":{"cwd":"/nonexistent"}')
    assert "ENGINE" in shim(env, event, tmp)


def test_a_later_cwd_cannot_turn_the_check_on(setup):
    tmp, data, plain, env = setup
    event = bash_event(cwd(plain), SQL, f'"tool_response":{{{cwd(data)}}}')
    assert "ENGINE" not in shim(env, event, tmp)
    # A cwd inside what the tool was given doesn't count either.
    event = bash_event(
        cwd(plain), '"tool_input":{"command":"sqlite3 shop.db \\"SELECT 1\\"",'
        + cwd(data) + "}")
    assert "ENGINE" not in shim(env, event, tmp)


def test_a_cwd_only_after_the_tool_input_is_not_read(setup):
    tmp, data, plain, env = setup
    event = bash_event(SQL, cwd(plain))  # unreadable: goes on, as before
    assert "ENGINE" in shim(env, event, tmp)


@pytest.mark.parametrize("value", [
    '"/x\\"y"',            # an escaped quote
    '"with-data"',         # relative: never against the shim's own folder
    '""', None])           # empty, missing
def test_a_cwd_it_cannot_read_goes_on(setup, value):
    tmp, data, plain, env = setup
    parts = ([] if value is None else ['"cwd":' + value]) + [SQL]
    assert "ENGINE" in shim(env, bash_event(*parts), tmp)


def test_an_absolute_path_that_is_no_folder_stops_as_before(setup):
    tmp, data, plain, env = setup
    event = bash_event(cwd(tmp / "nowhere"), SQL)
    assert "ENGINE" not in shim(env, event, tmp)


def test_a_data_md_that_is_not_a_file_is_never_read(setup):
    """A FIFO named DATA.md would leave the shim waiting for ever."""
    tmp, data, plain, env = setup
    os.mkfifo(plain / "DATA.md")
    event = bash_event(cwd(plain), SQL)
    assert "ENGINE" not in shim(env, event, tmp)


def test_session_start_takes_the_same_cwd(setup):
    tmp, data, plain, env = setup
    start = '"hook_event_name":"SessionStart"'
    # No DATA.md in the event's own cwd: stop before the checker starts.
    event = "{" + ",".join([start, cwd(plain),
                            f'"other":{{{cwd(data)}}}']) + "}"
    assert "ENGINE" not in shim(env, event, tmp)
    event = "{" + ",".join([start, cwd(data)]) + "}"
    assert "ENGINE" in shim(env, event, tmp)  # the checker starts
    # Relative: can't be read, so it goes on to the checker.
    marker = tmp / "ran"
    (tmp / "bin" / "uv").write_text(
        f"#!/bin/sh\ncase \"$1 $2\" in \"python find\") echo /opt/py; "
        f"exit 0 ;; esac\n: > '{marker}'\nexit 0\n", encoding="utf-8")
    event = "{" + ",".join([start, '"cwd":"plain"']) + "}"
    shim(env, event, tmp)
    assert marker.exists()
