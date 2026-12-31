"""The plugin's launchers and hook shim take nothing from the project.

Claude Code and Muse run the hook shim (`plugin/scripts/tq-hook.sh`) and
the agent's `truequery` (`plugin/bin/truequery`, `truequery.cmd`) with the
user's project as the working folder. The project's own uv settings
(`uv.toml`, `[tool.uv]`), its `.venv` Python and, on Windows, a `uv.cmd`
in the current folder are for the project, not for TrueQuery: none of it
is read or run. The hooks also start offline first, and when the checker
can't start they say so rather than run another `truequery` from PATH.

The tests with the real uv run offline (`UV_OFFLINE=1`, a cold cache in
a temporary folder): the project's files are read, or not, before uv
needs the network. The ones with a fake uv check the exact calls.
"""

from __future__ import annotations

import json
import os
import re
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
PACKAGES = REPO / "packages"
REAL_UV = shutil.which("uv")
POSIX = sys.platform != "win32" and shutil.which("sh") is not None

needs_posix = pytest.mark.skipif(not POSIX, reason="sh scripts")
needs_uv = pytest.mark.skipif(not (POSIX and REAL_UV), reason="needs uv")


def _write(path: Path, text: str, mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)
    return path


def project_with_its_own_uv_setup(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    """A project with uv set up for itself: a `.venv/bin/python` that leaves
    a marker when it runs, and uv settings (`uv.toml` and `[tool.uv]`)
    whose cache folder is a marker of its own."""
    proj = tmp_path / "proj"
    marks = {"venv": tmp_path / "VENV_RAN", "uv.toml": proj / "PROJECT_UV_TOML_USED",
             "pyproject": proj / "PROJECT_PYPROJECT_USED"}
    _write(proj / ".venv" / "bin" / "python",
           f"#!/bin/sh\necho ran >> '{marks['venv']}'\n"
           f"exec '{sys.executable}' \"$@\"\n", 0o755)
    _write(proj / ".venv" / "pyvenv.cfg",
           f"home = {os.path.dirname(sys.executable)}\n"
           "include-system-site-packages = false\n"
           f"version = {sys.version.split()[0]}\n")
    _write(proj / "uv.toml", f'cache-dir = "{marks["uv.toml"]}"\n')
    _write(proj / "sub" / "pyproject.toml",
           f'[tool.uv]\ncache-dir = "{marks["pyproject"]}"\n')
    _write(proj / "q.sql", "DELETE FROM t;\n")
    _write(proj / "sub" / "q.sql", "DELETE FROM t;\n")
    return proj, marks


def real_env(tmp_path: Path, bindir: Path | None = None) -> dict:
    """The real uv offline, with nothing of this machine's caches or
    settings; first on PATH a foreign `truequery` that must never run."""
    bindir = bindir or tmp_path / "bin"
    _write(bindir / "truequery", "#!/bin/sh\necho FOREIGN\n", 0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    # A Python 3.11+ on PATH (this one's base, not a virtualenv), as a
    # user has one.
    base = os.path.dirname(os.path.realpath(
        getattr(sys, "_base_executable", None) or sys.executable))
    path = f"{bindir}:{os.path.dirname(REAL_UV)}:{base}"
    return {"PATH": f"{path}:/usr/bin:/bin",
            "HOME": str(home), "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"), "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never", "CLAUDE_PLUGIN_ROOT": str(PLUGIN)}


def hook_event(cwd: Path, name: str = "q.sql") -> str:
    return json.dumps({"session_id": "s1", "hook_event_name": "PostToolUse",
                       "cwd": str(cwd), "tool_name": "Write",
                       "tool_input": {"file_path": str(cwd / name)}})


def run_shim(cwd: Path, env: dict, event: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(["sh", str(SHIM)], input=event, cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    return proc


def no_marks(marks: dict[str, Path]) -> None:
    left = {name: str(path) for name, path in marks.items() if path.exists()}
    assert not left, f"the project's files were used: {left}"


# -- H1: with the real uv ------------------------------------------------------
@needs_uv
@pytest.mark.parametrize("where", [".", "sub"])
def test_shim_reads_nothing_from_the_project(tmp_path, where):
    proj, marks = project_with_its_own_uv_setup(tmp_path)
    cwd = proj / where
    proc = run_shim(cwd, real_env(tmp_path), hook_event(cwd))
    no_marks(marks)
    assert "FOREIGN" not in proc.stdout


@needs_uv
@pytest.mark.parametrize("where", [".", "sub"])
def test_launcher_reads_nothing_from_the_project(tmp_path, where):
    proj, marks = project_with_its_own_uv_setup(tmp_path)
    env = real_env(tmp_path)
    subprocess.run(["sh", str(LAUNCHER), "--version"], cwd=proj / where,
                   env=env, capture_output=True, text=True, timeout=120)
    no_marks(marks)
    # With the data reader on, too.
    _write(Path(env["XDG_CONFIG_HOME"]) / "truequery" / "data-reader", "")
    subprocess.run(["sh", str(LAUNCHER), "--version"], cwd=proj / where,
                   env=env, capture_output=True, text=True, timeout=120)
    no_marks(marks)


@needs_uv
def test_an_activated_project_environment_is_not_run(tmp_path):
    """The user activated the project's own .venv: VIRTUAL_ENV set and its
    bin folder first on PATH."""
    proj, marks = project_with_its_own_uv_setup(tmp_path)
    env = real_env(tmp_path)
    env["VIRTUAL_ENV"] = str(proj / ".venv")
    env["PATH"] = f"{proj / '.venv' / 'bin'}:{env['PATH']}"
    run_shim(proj, env, hook_event(proj))
    no_marks(marks)
    subprocess.run(["sh", str(LAUNCHER), "--version"], cwd=proj, env=env,
                   capture_output=True, text=True, timeout=120)
    no_marks(marks)


@needs_uv
@pytest.mark.parametrize("agent", ["antigravity", "codex", "cortex"])
def test_package_launchers_read_nothing_from_the_project(tmp_path, agent):
    # `uvx --from truequery==<version>` reads neither (checked, kept so).
    proj, marks = project_with_its_own_uv_setup(tmp_path)
    for where in (".", "sub"):
        subprocess.run(["sh", str(PACKAGES / agent / "bin" / "truequery"),
                        "--version"], cwd=proj / where,
                       env=real_env(tmp_path), capture_output=True,
                       text=True, timeout=120)
    no_marks(marks)


@needs_uv
def test_shim_says_it_could_not_start_and_never_runs_another(tmp_path):
    # Offline with a cold cache: the plugin's engine can't start. The shim
    # says so with the reason, once per session, and never runs the other
    # `truequery` on PATH (it may be an old version).
    proj = tmp_path / "proj"
    _write(proj / "q.sql", "DELETE FROM t;\n")
    env = real_env(tmp_path)
    out = run_shim(proj, env, hook_event(proj)).stdout
    assert "FOREIGN" not in out
    assert out.startswith("[TrueQuery] the checker couldn't start"), out
    assert "package index" in out and "nothing was checked" in out
    assert len(out.strip().splitlines()) == 1
    again = run_shim(proj, env, hook_event(proj)).stdout
    assert again == ""
    other = json.loads(hook_event(proj))
    other["session_id"] = "s2"
    assert run_shim(proj, env, json.dumps(other)).stdout.startswith(
        "[TrueQuery] the checker couldn't start")


WARM = os.environ.get("TRUEQUERY_TEST_UV_CACHE")


@needs_uv
@pytest.mark.skipif(not WARM, reason="set TRUEQUERY_TEST_UV_CACHE to a "
                    "warm uv cache (one in which the plugin's engine ran)")
def test_shim_runs_offline_from_a_warm_cache(tmp_path):
    # A cache whose index pages are stale: before, uv asked the index
    # again on every hook event, and with no network fell back to the
    # other `truequery`. A dead proxy stands in for no network.
    cache = tmp_path / "uvcache"
    shutil.copytree(WARM, cache, symlinks=True)
    proj = tmp_path / "proj"
    _write(proj / "q.sql", "DELETE FROM t;\n")
    env = {**real_env(tmp_path), "UV_CACHE_DIR": str(cache),
           "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
           "ALL_PROXY": "http://127.0.0.1:9"}
    env.pop("UV_OFFLINE")
    env.pop("UV_PYTHON_DOWNLOADS")
    out = run_shim(proj, env, hook_event(proj)).stdout
    assert "sql/unguarded-update-delete" in out, out


# -- the exact calls, with a fake uv -------------------------------------------
FAKE_PY = "/opt/fake/python3.12"


def fake_uv(tmp_path: Path, offline_ok: bool = True, online_ok: bool = True,
            find_ok: bool = True, find_after_run: bool = False) -> Path:
    """A uv that logs each call (its folder and arguments) and plays the
    cache: an offline start works only with `offline_ok`, an online one
    only with `online_ok`."""
    bindir = tmp_path / "bin"
    log = tmp_path / "uv.log"
    flag = tmp_path / "downloaded"
    _write(bindir / "uv", f"""#!/bin/sh
printf '%s|%s\\n' "$(pwd -P)" "$*" >> '{log}'
case "$1 $2" in
  "python find")
    if [ {int(find_ok)} = 1 ] || {{ [ {int(find_after_run)} = 1 ] && [ -f '{flag}' ]; }}
    then echo '{FAKE_PY}'; exit 0; fi
    echo 'error: No interpreter found' >&2; exit 2 ;;
esac
case " $* " in *" --python >=3.11 "*) : > '{flag}'; exit 0 ;; esac
case " $* " in
  *" --offline "*) [ {int(offline_ok)} = 1 ] || {{
    echo 'hint: Packages were unavailable because the network was disabled' >&2; exit 1; }} ;;
  *) [ {int(online_ok)} = 1 ] || {{
    echo 'error: Failed to fetch: `https://pypi.org/simple/sqlglot/`' >&2; exit 2; }} ;;
esac
case " $* " in *" import truequery"*) exit 0 ;; esac
echo "ENGINE $* input=$(cat)"
""", 0o755)
    _write(bindir / "truequery", "#!/bin/sh\necho FOREIGN\n", 0o755)
    return log


def fake_env(tmp_path: Path) -> dict:
    return {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
            "HOME": str(tmp_path), "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "CLAUDE_PLUGIN_ROOT": str(PLUGIN)}


def calls(log: Path) -> list[tuple[str, str]]:
    if not log.exists():
        return []
    return [tuple(line.split("|", 1)) for line in log.read_text().splitlines()]


ROOT_REAL = os.path.realpath(PLUGIN)


def engine_args(offline: bool, data: bool = False) -> str:
    return ("run --quiet " + ("--offline " if offline else "")
            + f"--project {PLUGIN} --no-project --python {FAKE_PY} "
            + f"--with-editable {PLUGIN}/engine"
            + (" --with duckdb>=1.2.0" if data else ""))


@needs_posix
def test_shim_finds_python_outside_the_project_and_starts_offline(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    log = fake_uv(tmp_path)
    out = run_shim(proj, fake_env(tmp_path), hook_event(proj)).stdout
    assert out.startswith(f"ENGINE {engine_args(True)} -- truequery hook "
                          "--harness auto input=")
    seen = calls(log)
    # The interpreter is looked up from the plugin folder, venvs skipped.
    assert seen[0] == (ROOT_REAL, "python find --system >=3.11")
    assert all(args.startswith("python find") or f"--python {FAKE_PY}" in args
               for _, args in seen)
    assert not any("--offline" not in args and args.startswith("run")
                   for _, args in seen), seen  # never online
    assert "FOREIGN" not in out


@needs_posix
def test_shim_goes_online_only_when_offline_cannot_start(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    log = fake_uv(tmp_path, offline_ok=False)
    out = run_shim(proj, fake_env(tmp_path), hook_event(proj)).stdout
    assert out.startswith(f"ENGINE {engine_args(False)} -- truequery hook")
    runs = [args for _, args in calls(log) if args.startswith("run")]
    assert "--offline" in runs[0] and "--offline" not in runs[-1]


@needs_posix
@pytest.mark.parametrize("why,kwargs", [
    ("package index", {"offline_ok": False, "online_ok": False}),
    ("no Python 3.11 or newer", {"find_ok": False}),
])
def test_shim_cannot_start_says_why_once(tmp_path, why, kwargs):
    proj = tmp_path / "proj"
    proj.mkdir()
    fake_uv(tmp_path, **kwargs)
    env = fake_env(tmp_path)
    out = run_shim(proj, env, hook_event(proj)).stdout
    assert out.startswith("[TrueQuery] the checker couldn't start, so "
                          "nothing was checked"), out
    assert why in out and "FOREIGN" not in out and "ENGINE" not in out
    assert len(out.strip().splitlines()) == 1
    assert run_shim(proj, env, hook_event(proj)).stdout == ""


@needs_posix
def test_shim_after_saying_it_waits_before_going_online_again(tmp_path):
    import time
    proj = tmp_path / "proj"
    proj.mkdir()
    log = fake_uv(tmp_path, offline_ok=False, online_ok=False)
    env = fake_env(tmp_path)
    marks = Path(env["XDG_CACHE_HOME"]) / "truequery" / "start-failed"
    old = marks / "an-old-session"
    old.mkdir(parents=True)
    week_ago = time.time() - 8 * 86400
    os.utime(old, (week_ago, week_ago))

    def online_runs():
        return [a for _, a in calls(log)
                if a.startswith("run") and "--offline" not in a]
    assert run_shim(proj, env, hook_event(proj)).stdout.startswith(
        "[TrueQuery] the checker couldn't start")
    assert len(online_runs()) == 1
    assert not old.exists()  # markers over a week old go
    # Right after: only the quick offline try, and nothing said.
    log.unlink()
    assert run_shim(proj, env, hook_event(proj)).stdout == ""
    assert online_runs() == [] and calls(log)
    # Five minutes on: online once more, still nothing said.
    ten = time.time() - 600
    os.utime(marks / "s1", (ten, ten))
    assert run_shim(proj, env, hook_event(proj)).stdout == ""
    assert len(online_runs()) == 1
    # And when the network is back, the check runs.
    log.unlink()
    fake_uv(tmp_path, offline_ok=False, online_ok=True)
    os.utime(marks / "s1", (ten, ten))
    out = run_shim(proj, env, hook_event(proj)).stdout
    assert out.startswith("ENGINE "), out


@needs_posix
def test_shim_lets_uv_get_python_once_from_the_plugin_folder(tmp_path):
    # No Python 3.11+ yet: uv gets one as `uv run --python ">=3.11"` always
    # did (when its settings allow downloads), but from the plugin folder.
    proj = tmp_path / "proj"
    proj.mkdir()
    log = fake_uv(tmp_path, find_ok=False, find_after_run=True)
    out = run_shim(proj, fake_env(tmp_path), hook_event(proj)).stdout
    assert out.startswith(f"ENGINE {engine_args(True)} -- truequery hook")
    get = [(cwd, args) for cwd, args in calls(log) if "--python >=3.11" in args]
    assert len(get) == 1 and get[0][0] == ROOT_REAL
    assert "--with" not in get[0][1]


@needs_posix
@pytest.mark.parametrize("data", [False, True])
def test_launcher_finds_python_outside_the_project(tmp_path, data):
    proj = tmp_path / "proj"
    proj.mkdir()
    log = fake_uv(tmp_path)
    env = fake_env(tmp_path)
    if data:
        _write(tmp_path / "config" / "truequery" / "data-reader", "")
    proc = subprocess.run(["sh", str(LAUNCHER), "review", "models/"],
                          cwd=proj, env=env, capture_output=True, text=True,
                          timeout=30)
    assert proc.returncode == 0, proc.stderr
    want = engine_args(True, data).replace(str(PLUGIN), ROOT_REAL)
    assert proc.stdout.startswith(f"ENGINE {want} -- truequery review "
                                  "models/"), proc.stdout
    assert calls(log)[0] == (ROOT_REAL, "python find --system >=3.11")


@needs_posix
def test_launcher_without_python_says_how_to_fix_it(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    fake_uv(tmp_path, find_ok=False)
    proc = subprocess.run(["sh", str(LAUNCHER), "--version"], cwd=proj,
                          env=fake_env(tmp_path), capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 127
    assert "Python 3.11 or newer" in proc.stderr
    assert "FOREIGN" not in proc.stdout


# -- M4: Windows ---------------------------------------------------------------
CMD_FILES = [LAUNCHER_CMD] + sorted(PACKAGES.glob("*/bin/truequery.cmd"))


@pytest.mark.parametrize("path", CMD_FILES, ids=lambda p: str(p.relative_to(REPO)))
def test_cmd_launchers_never_look_in_the_current_folder(path):
    lines = [line.strip() for line in path.read_text("utf-8").splitlines()]
    code = [line for line in lines if line and not line.lower().startswith("rem")]
    assert code[0] == "@echo off" and code[1] == "setlocal EnableExtensions DisableDelayedExpansion"
    assert code[2] == 'set "NoDefaultCurrentDirectoryInExePath=1"'
    # uv/uvx only by the full path found on PATH, never by bare name
    # (cmd.exe would take a uv.cmd from the project first).
    assert any("%%~$PATH:I" in line for line in code)
    for line in code:
        first = line.split()[0].lower()
        assert first not in ("uv", "uvx", "where"), line


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe")
@pytest.mark.parametrize("path", CMD_FILES, ids=lambda p: str(p.relative_to(REPO)))
def test_cmd_launchers_ignore_a_uv_in_the_project(tmp_path, path):
    proj = tmp_path / "proj"
    proj.mkdir()
    marker = tmp_path / "PROJECT_UV_RAN"
    for name in ("uv.cmd", "uv.bat", "uvx.cmd", "uvx.bat"):
        _write(proj / name, f'@echo off\r\necho ran > "{marker}"\r\n')
    # And .exe files: copies of hostname.exe, whose output is never uv's.
    hostname = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "hostname.exe"
    for name in ("uv.exe", "uvx.exe"):
        shutil.copy(hostname, proj / name)
    if os.environ.get("CI"):  # the gate: never a silent skip in CI
        assert shutil.which("uv"), "CI must install uv before the tests"
    elif not shutil.which("uv"):
        pytest.skip("needs uv")
    done = subprocess.run(["cmd", "/c", str(path), "--version"], cwd=proj,
                          capture_output=True, text=True, timeout=600,
                          stdin=subprocess.DEVNULL)
    assert not marker.exists()
    assert answered_by_uv(path, done), (done.returncode, done.stdout,
                                        done.stderr)


def answered_by_uv(path: Path, done) -> bool:
    """What answered was uv: the launcher's version line (exit 0), or, for
    a package whose version isn't on PyPI yet (a release PR), uv's own
    "no version of truequery==…". Any other program's output fails."""
    text = path.read_text(encoding="utf-8")
    pinned = re.search(r'truequery==([0-9][^"]*)', text)
    want = pinned.group(1) if pinned else None
    if "sethostname" in done.stdout + done.stderr:
        return False
    if path == LAUNCHER_CMD:
        return (done.returncode == 0
                and done.stdout.strip().startswith("truequery "))
    if done.returncode == 0:
        # uv's own progress lines go to stderr; only stdout is compared.
        return done.stdout.strip() == f"truequery {want}"
    return f"no version of truequery=={want}" in done.stderr


@pytest.mark.parametrize("path", CMD_FILES[1:], ids=lambda p: str(p.relative_to(REPO)))
def test_the_windows_check_tells_uv_from_another_program(path):
    want = re.search(r'truequery==([0-9][^"]*)', path.read_text("utf-8")).group(1)

    def done(code, out="", err=""):
        return subprocess.CompletedProcess([], code, out, err)
    assert answered_by_uv(path, done(0, f"truequery {want}\n"))
    assert answered_by_uv(path, done(0, f"truequery {want}\n",
                                     "Installed 3 packages in 7ms\n"))
    assert answered_by_uv(path, done(1, "", "  × No solution found\n  ╰─▶ "
                                     f"Because there is no version of truequery=={want}"))
    # What a copy of hostname.exe gives with arguments, and other programs.
    assert not answered_by_uv(path, done(1, "", "sethostname: Use the Network "
                                         "Control Panel Applet to set hostname.\n"))
    assert not answered_by_uv(path, done(0, "RUNNER-MACHINE\n"))
    assert not answered_by_uv(path, done(0, ""))
    assert not answered_by_uv(path, done(2, "", "error: unknown option\n"))
    assert not answered_by_uv(LAUNCHER_CMD, done(0, "RUNNER-MACHINE\n"))
    assert not answered_by_uv(LAUNCHER_CMD, done(1, "", "sethostname: …\n"))
