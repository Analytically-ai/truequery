"""The Python settings the launchers hand to uv and the engine.

`PYTHONPATH` and `PYTHONHOME` are the user's settings for their own
Python work. The engine needs neither, and an entry in `PYTHONPATH` that
is empty or relative means the current folder, which for the hooks is the
project. So the hook shim and every launcher clear both before they call
uv or uvx.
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
CMD_FILES = [PLUGIN / "bin" / "truequery.cmd",
             *sorted((REPO / "packages").glob("*/bin/truequery.cmd"))]
PACKAGE_SH = sorted((REPO / "packages").glob("*/bin/truequery"))
POSIX = sys.platform != "win32" and shutil.which("sh") is not None
needs_posix = pytest.mark.skipif(not POSIX, reason="sh scripts")

EVENT = ('{"session_id":"s1","hook_event_name":"%s","cwd":"%s",'
         '"tool_name":"Write","tool_input":{"file_path":"%s/q.sql"}}')


def fake(tmp_path: Path, name: str) -> Path:
    """A uv (or uvx) that records the two settings for each call."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / f"{name}.env"
    tool = bindir / name
    tool.write_text(f"""#!/bin/sh
printf 'path=%s|home=%s\\n' "${{PYTHONPATH-<unset>}}" \\
  "${{PYTHONHOME-<unset>}}" >> '{log}'
case "$1 $2" in "python find") echo /opt/fake/python3.12; exit 0 ;; esac
case " $* " in *" import truequery"*) exit 0 ;; esac
cat >/dev/null
echo ENGINE
""", encoding="utf-8")
    tool.chmod(0o755)
    return log


def run(script: Path, tmp_path: Path, args=(), stdin=""):
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
           "HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "XDG_CONFIG_HOME": str(tmp_path / "config"),
           "CLAUDE_PLUGIN_ROOT": str(PLUGIN),
           "PYTHONPATH": ":/opt/mylib", "PYTHONHOME": "/opt/elsewhere"}
    return subprocess.run(["sh", str(script), *args], input=stdin, cwd=proj,
                          env=env, capture_output=True, text=True, timeout=60)


@needs_posix
@pytest.mark.parametrize("event", ["SessionStart", "PostToolUse"])
def test_shim_clears_pythonpath_and_pythonhome(tmp_path, event):
    log = fake(tmp_path, "uv")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "DATA.md").write_text("# Data\n", encoding="utf-8")
    done = run(SHIM, tmp_path, stdin=EVENT % (event, proj, proj))
    assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
    assert set(log.read_text().splitlines()) == {"path=<unset>|home=<unset>"}


@needs_posix
def test_launcher_clears_pythonpath_and_pythonhome(tmp_path):
    log = fake(tmp_path, "uv")
    done = run(LAUNCHER, tmp_path, args=["--version"])
    assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
    assert set(log.read_text().splitlines()) == {"path=<unset>|home=<unset>"}


@needs_posix
@pytest.mark.parametrize("path", PACKAGE_SH,
                         ids=lambda p: str(p.relative_to(REPO)))
def test_package_launchers_clear_pythonpath_and_pythonhome(tmp_path, path):
    log = fake(tmp_path, "uvx")
    done = run(path, tmp_path, args=["--version"])
    assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
    assert set(log.read_text().splitlines()) == {"path=<unset>|home=<unset>"}


@pytest.mark.parametrize("path", CMD_FILES,
                         ids=lambda p: str(p.relative_to(REPO)))
def test_cmd_launchers_clear_pythonpath_and_pythonhome(path):
    code = [line.strip() for line in
            path.read_text(encoding="utf-8").splitlines()]
    first_call = next(i for i, line in enumerate(code)
                      if line.startswith('"%TQUV'))
    for name in ("PYTHONPATH", "PYTHONHOME"):
        at = code.index(f'set "{name}="')
        assert at < first_call, name


# -- the interpreter search skips an activated environment -----------------------
def path_logging_uv(tmp_path: Path) -> Path:
    """A uv that records the PATH each `python find` and Python download
    runs with."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "find.path"
    tool = bindir / "uv"
    tool.write_text(f"""#!/bin/sh
case "$1 $2" in "python find")
  printf 'find %s\\n' "$PATH" >> '{log}'
  [ -f '{tmp_path}/have-python' ] || exit 2
  echo /opt/fake/python3.12; exit 0 ;; esac
case " $* " in *" --python >=3.11 "*)
  printf 'get %s\\n' "$PATH" >> '{log}'; : > '{tmp_path}/have-python'; exit 0 ;; esac
case " $* " in *" import truequery"*) exit 0 ;; esac
cat >/dev/null
echo ENGINE
""", encoding="utf-8")
    tool.chmod(0o755)
    return log


@needs_posix
@pytest.mark.parametrize("script", ["shim", "launcher"])
def test_python_search_skips_an_activated_environment(tmp_path, script):
    log = path_logging_uv(tmp_path)
    proj = tmp_path / "proj"
    for sub in (".venv/bin", "tools", "conda/bin"):
        (proj / sub).mkdir(parents=True)
    conda = tmp_path / "conda"
    (conda / "bin").mkdir(parents=True)
    keep = f"{tmp_path / 'bin'}:/usr/bin:/bin"
    env = {"PATH": f"{proj}/.venv/bin:{proj}/tools:{conda}/bin:tools::"
                   + keep,
           "VIRTUAL_ENV": str(proj / ".venv"), "CONDA_PREFIX": str(conda),
           "HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "XDG_CONFIG_HOME": str(tmp_path / "config"),
           "CLAUDE_PLUGIN_ROOT": str(PLUGIN)}
    event = EVENT % ("PostToolUse", proj, proj)
    target = SHIM if script == "shim" else LAUNCHER
    args = [] if script == "shim" else ["--version"]
    done = subprocess.run(["sh", str(target), *args], input=event, cwd=proj,
                          env=env, capture_output=True, text=True,
                          timeout=60)
    assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
    seen = log.read_text().splitlines()
    # find (none yet), get one, find again: each without the environment's
    # folders, any folder in the project, or a relative entry.
    assert seen == [f"find {keep}", f"get {keep}", f"find {keep}"], seen


@needs_posix
@pytest.mark.parametrize("script", ["shim", "launcher"])
def test_python_search_skips_environments_however_path_spells_them(
        tmp_path, script):
    log = path_logging_uv(tmp_path)
    proj = tmp_path / "proj"
    for sub in (".venv/bin", "tools", "sub", "env/bin", "env/conda-meta",
                "bare/bin"):
        (proj / sub).mkdir(parents=True)
    (proj / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (proj / ".git").mkdir()  # the project's root, seen from proj/sub
    alias = tmp_path / "alias"
    alias.symlink_to(proj)
    keep = f"{tmp_path / 'bin'}:/usr/bin:/bin"
    path = ":".join([
        f"{proj}/.venv/bin/",          # a venv on PATH, no VIRTUAL_ENV
        f"{alias}/.venv//bin",         # the same, through a link
        f"{proj}/env/bin",             # a conda environment, no CONDA_PREFIX
        f"{alias}/bare/bin",           # VIRTUAL_ENV through another spelling
        f"{alias}/tools",              # the project, through a link
        f"{tmp_path}/no-such-folder",  # adds nothing
    ]) + ":" + keep
    env = {"PATH": path, "VIRTUAL_ENV": str(proj / "bare"),
           "HOME": str(tmp_path / "home"),
           "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "XDG_CONFIG_HOME": str(tmp_path / "config"),
           "CLAUDE_PLUGIN_ROOT": str(PLUGIN)}
    # The launcher from a folder inside the project; the shim from the
    # project, as hooks run.
    target, args, cwd = ((SHIM, [], proj) if script == "shim"
                         else (LAUNCHER, ["--version"], proj / "sub"))
    if script == "shim":
        env["PWD"] = str(alias)  # the shell's own spelling of the folder
    done = subprocess.run(["sh", str(target), *args], cwd=cwd, env=env,
                          input=EVENT % ("PostToolUse", proj, proj),
                          capture_output=True, text=True, timeout=60)
    assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
    seen = log.read_text().splitlines()
    assert seen == [f"find {keep}", f"get {keep}", f"find {keep}"], seen


@needs_posix
@pytest.mark.parametrize("script", ["shim", "launcher"])
def test_python_search_keeps_the_users_own_environments(tmp_path, script):
    """A conda base or a venv of the user's own, outside the project and
    not activated, stays on the search PATH; activated, it goes."""
    log = path_logging_uv(tmp_path)
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / ".git").mkdir()
    base = tmp_path / "miniconda3"
    for sub in ("bin", "conda-meta"):
        (base / sub).mkdir(parents=True)
    venv = tmp_path / "tools-venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    rest = f"{tmp_path / 'bin'}:/usr/bin:/bin"
    target, args, cwd = ((SHIM, [], proj) if script == "shim"
                         else (LAUNCHER, ["--version"], proj / "sub"))
    for activated, keep in (
            ({}, f"{base}/bin:{venv}/bin:{rest}"),
            ({"CONDA_PREFIX": str(base), "VIRTUAL_ENV": str(venv)}, rest)):
        log.unlink(missing_ok=True)
        (tmp_path / "have-python").unlink(missing_ok=True)
        env = {"PATH": f"{base}/bin:{venv}/bin:{rest}",
               "HOME": str(tmp_path / "home"),
               "XDG_CACHE_HOME": str(tmp_path / "cache"),
               "XDG_CONFIG_HOME": str(tmp_path / "config"),
               "CLAUDE_PLUGIN_ROOT": str(PLUGIN), **activated}
        done = subprocess.run(["sh", str(target), *args], cwd=cwd, env=env,
                              input=EVENT % ("PostToolUse", proj, proj),
                              capture_output=True, text=True, timeout=60)
        assert "ENGINE" in done.stdout, (done.stdout, done.stderr)
        seen = log.read_text().splitlines()
        assert seen == [f"find {keep}", f"get {keep}", f"find {keep}"], (
            activated, seen)


@pytest.mark.parametrize("path", CMD_FILES[:1],
                         ids=lambda p: str(p.relative_to(REPO)))
def test_cmd_python_search_skips_an_activated_environment(path):
    text = path.read_text(encoding="utf-8")
    for label in (":findpy", ":getpy"):
        body = text.split("\n" + label, 1)[1].split("exit /b", 1)[0]
        assert "call :searchpath" in body, label
    body = text.split("\n:searchpath\n", 1)[1]
    assert "VIRTUAL_ENV" in body and "CONDA_PREFIX" in body
    # Quotes out of PATH before the loop; each entry compared by its full
    # path with the project's root and the activated environments.
    assert 'set "TQREST=%PATH:"=%"' in body
    assert "pyvenv.cfg" not in body and "conda-meta" not in body
    for target in ("TQPROJ", "TQVENV", "TQCONDA"):
        assert f'if /i "%%~fP"=="%{target}%" set "TQDROP=1"' in body, target
    assert 'if exist "%TQUP%\\.git"' in body
    # Nothing inherited stands in for the search's answer.
    findpy = text.split("\n:findpy", 1)[1].split("exit /b", 1)[0]
    assert findpy.index('set "TQFOUND="') < findpy.index("for /f")
