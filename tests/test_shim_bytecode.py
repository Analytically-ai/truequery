"""Where the plugin's launchers put Python's bytecode cache.

With a cache folder of the user's own (`XDG_CACHE_HOME`, else
`$HOME/.cache`; `%LOCALAPPDATA%` on Windows), bytecode goes there. With
none (some harnesses run hooks with a cleared environment), no bytecode is
written at all (`PYTHONDONTWRITEBYTECODE=1`): never a fixed folder in a
shared place such as the temp folder, and never the plugin folder.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "plugin"
SHIM = PLUGIN / "scripts" / "tq-hook.sh"
LAUNCHER = PLUGIN / "bin" / "truequery"
LAUNCHER_CMD = PLUGIN / "bin" / "truequery.cmd"
POSIX = sys.platform != "win32" and shutil.which("sh") is not None
needs_posix = pytest.mark.skipif(not POSIX, reason="sh scripts")

EVENT = ('{"session_id":"s1","hook_event_name":"PostToolUse","cwd":"%s",'
         '"tool_name":"Write","tool_input":{"file_path":"%s/q.sql"}}')


def fake_uv(tmp_path: Path) -> Path:
    """A uv that records, for each engine run, the two bytecode settings
    it was started with."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "uv.env"
    uv = bindir / "uv"
    uv.write_text(f"""#!/bin/sh
case "$1 $2" in "python find") echo /opt/fake/python3.12; exit 0 ;; esac
printf 'prefix=%s|dont=%s\\n' "${{PYTHONPYCACHEPREFIX-<unset>}}" \\
  "${{PYTHONDONTWRITEBYTECODE-<unset>}}" >> '{log}'
case " $* " in *" import truequery"*) exit 0 ;; esac
cat >/dev/null
echo ENGINE
""", encoding="utf-8")
    uv.chmod(0o755)
    return log


def run(script: Path, tmp_path: Path, env: dict, args=(), stdin=""):
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    full = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
            "CLAUDE_PLUGIN_ROOT": str(PLUGIN), **env}
    return subprocess.run(["sh", str(script), *args], input=stdin, cwd=proj,
                          env=full, capture_output=True, text=True,
                          timeout=60)


def settings(log: Path) -> set[str]:
    return set(log.read_text().splitlines())


@needs_posix
@pytest.mark.parametrize("script", ["shim", "launcher"])
def test_no_cache_folder_means_no_bytecode_and_no_shared_folder(tmp_path,
                                                                script):
    """`env -i`: no HOME, no XDG_CACHE_HOME. TMPDIR points at a folder of
    the test's own, standing for the shared temp folder."""
    log = fake_uv(tmp_path)
    shared = tmp_path / "shared-tmp"
    shared.mkdir()
    proj = tmp_path / "proj"
    if script == "shim":
        done = run(SHIM, tmp_path, {"TMPDIR": str(shared)},
                   stdin=EVENT % (proj, proj))
    else:
        done = run(LAUNCHER, tmp_path, {"TMPDIR": str(shared)},
                   args=["--version"])
    assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
    assert settings(log) == {"prefix=<unset>|dont=1"}
    assert list(shared.iterdir()) == []  # nothing made in the temp folder


@needs_posix
@pytest.mark.parametrize("script", ["shim", "launcher"])
def test_bytecode_goes_to_the_users_own_cache(tmp_path, script):
    log = fake_uv(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    for env, cache in (({"HOME": str(home)}, home / ".cache"),
                       ({"HOME": str(home),
                         "XDG_CACHE_HOME": str(tmp_path / "xdg")},
                        tmp_path / "xdg")):
        log.unlink(missing_ok=True)
        if script == "shim":
            done = run(SHIM, tmp_path, env, stdin=EVENT % (proj, proj))
        else:
            done = run(LAUNCHER, tmp_path, env, args=["--version"])
        assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
        assert settings(log) == {
            f"prefix={cache}/truequery/pycache|dont=<unset>"}


@needs_posix
def test_shim_cannot_start_without_a_cache_folder_still_says_so(tmp_path):
    """The once-a-session marker lives in the user's cache. With none, the
    line is said every time, and nothing is made in the temp folder."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text("#!/bin/sh\necho 'error: No interpreter found' >&2\n"
                  "exit 2\n", encoding="utf-8")
    uv.chmod(0o755)
    shared = tmp_path / "shared-tmp"
    shared.mkdir()
    proj = tmp_path / "proj"
    for _ in range(2):
        done = run(SHIM, tmp_path, {"TMPDIR": str(shared)},
                   stdin=EVENT % (proj, proj))
        assert done.stdout.startswith(
            "[TrueQuery] the checker couldn't start"), done.stdout
    assert list(shared.iterdir()) == []


def test_cmd_launcher_never_uses_a_fixed_folder_for_bytecode():
    code = [line.strip() for line in
            LAUNCHER_CMD.read_text(encoding="utf-8").splitlines()]
    joined = "\n".join(code)
    # The cache only under the user's own LOCALAPPDATA; without it, none.
    assert 'if defined LOCALAPPDATA (set "PYTHONPYCACHEPREFIX=' \
        '%LOCALAPPDATA%\\truequery\\pycache") else (set ' \
        '"PYTHONPYCACHEPREFIX=" & set "PYTHONDONTWRITEBYTECODE=1")' in joined
    assert sum("PYTHONPYCACHEPREFIX" in line for line in code) == 1


def start_check_calls(tmp_path: Path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "uv.args"
    uv = bindir / "uv"
    uv.write_text(f"""#!/bin/sh
case "$1 $2" in "python find") echo /opt/fake/python3.12; exit 0 ;; esac
case " $* " in *" import truequery"*) printf '%s\\n' "$*" >> '{log}'; exit 0 ;; esac
cat >/dev/null
echo ENGINE
""", encoding="utf-8")
    uv.chmod(0o755)
    return log


@needs_posix
@pytest.mark.parametrize("script", ["shim", "launcher"])
def test_the_start_check_writes_no_bytecode(tmp_path, script):
    """`python -I` ignores PYTHONPYCACHEPREFIX, so the start check also
    passes -B: no bytecode next to the plugin's code."""
    log = start_check_calls(tmp_path)
    proj = tmp_path / "proj"
    env = {"HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "c")}
    if script == "shim":
        run(SHIM, tmp_path, env, stdin=EVENT % (proj, proj))
    else:
        run(LAUNCHER, tmp_path, env, args=["--version"])
    calls = log.read_text().splitlines()
    assert calls and all(c.endswith('-- python -I -B -c import truequery')
                         for c in calls), calls


def test_the_cmd_start_check_writes_no_bytecode():
    text = LAUNCHER_CMD.read_text(encoding="utf-8")
    assert text.count('python -I -c "import truequery"') == 0
    assert text.count('python -I -B -c "import truequery"') == 2


@needs_posix
@pytest.mark.parametrize("script", ["shim", "launcher"])
def test_a_relative_cache_folder_is_ignored(tmp_path, script):
    log = fake_uv(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    for env, want in (({"HOME": str(home), "XDG_CACHE_HOME": "rel/cache"},
                       f"prefix={home}/.cache/truequery/pycache|dont=<unset>"),
                      ({"HOME": "rel", "XDG_CACHE_HOME": "rel/cache"},
                       "prefix=<unset>|dont=1")):
        log.unlink(missing_ok=True)
        if script == "shim":
            done = run(SHIM, tmp_path, env, stdin=EVENT % (proj, proj))
        else:
            done = run(LAUNCHER, tmp_path, env, args=["--version"])
        assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
        assert settings(log) == {want}
    assert not (proj / "rel").exists()
