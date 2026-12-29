"""Tests for `truequery demo` (offline SQLite demo)."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from truequery import cli
from truequery.demo import runner

REPO = Path(__file__).resolve().parent.parent
SRC = str(REPO / "plugin" / "engine" / "src")


def _block_sockets(monkeypatch) -> None:
    def _deny(*args, **kwargs):
        raise AssertionError(
            f"offline violation: attempted network call with args={args!r}"
        )

    # Patch methods rather than replacing the socket.socket class so stdlib ssl
    # (imported by Path.as_uri() on Python 3.14) can still subclass socket.
    monkeypatch.setattr(socket.socket, "connect", _deny)
    monkeypatch.setattr(socket.socket, "connect_ex", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)


def test_demo_shows_fanout_fixed_numbers_and_receipt(tmp_path, monkeypatch, capsys):
    _block_sockets(monkeypatch)
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 0
    assert err == ""
    assert "A small shop in a temporary folder:" in out
    assert "result/join-fanout" in out
    assert "TrueQuery receipt" in out
    assert "no result findings by the checks that ran" in out
    assert "checked fixed.sql: no findings from the checks that ran." in out
    assert "verified fixed.sql" not in out
    assert "revenue inflated from\n610 to 1120" in out

    # Match planted inflated rows and fixed rows in table context (not bare digits).
    step1, step2 = out.split("Step 2: Fixed query (fixed.sql)", maxsplit=1)
    for row_pat in (
        r"1\s*\|\s*Avery\s*\|\s*440\s*\|\s*5",
        r"2\s*\|\s*Blake\s*\|\s*400\s*\|\s*4",
        r"3\s*\|\s*Casey\s*\|\s*190\s*\|\s*4",
        r"4\s*\|\s*Devon\s*\|\s*90\s*\|\s*4",
    ):
        assert re.search(row_pat, step1), f"missing planted row {row_pat!r} in:\n{step1}"
    for row_pat in (
        r"1\s*\|\s*Avery\s*\|\s*200\s*\|\s*5",
        r"2\s*\|\s*Blake\s*\|\s*200\s*\|\s*4",
        r"3\s*\|\s*Casey\s*\|\s*120\s*\|\s*4",
        r"4\s*\|\s*Devon\s*\|\s*90\s*\|\s*4",
    ):
        assert re.search(row_pat, step2), f"missing fixed row {row_pat!r} in:\n{step2}"

    # Next steps point to shipped commands only (R2-B1: Muse Code is a plugin,
    # never passed to `mcp --print-config`; MCP clients marked early access).
    assert "Next steps" in out
    assert "truequery detect <file.sql>" in out
    assert "truequery verify --query <file.sql>" in out
    assert "Install the plugin (Claude Code or Muse Code):" in out
    assert "claude plugin install truequery@analytically" in out
    assert "MCP for Cursor, VS Code (Copilot), Codex, Antigravity (early access):" in out
    assert "uvx truequery mcp --print-config <client>" in out
    assert "(client: cursor, vscode, codex or antigravity)" in out
    # Every suggested command pastes into a shell as one command.
    steps = out.split("Next steps", 1)[1]
    assert "|" not in steps
    assert "uvx truequery detect <file.sql>" in out
    assert "Other agents (Muse Code" not in out

    assert "Temporary folder removed." in out
    assert list(empty_cwd.iterdir()) == []


def test_demo_output_fits_80_columns_and_windows_console(
    tmp_path, monkeypatch, capsys
):
    _block_sockets(monkeypatch)
    monkeypatch.chdir(tmp_path)

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 0
    assert err == ""
    # Plain ASCII: encodes cleanly under Windows cp1252 and cp437 as well as UTF-8.
    out.encode("ascii")
    out.encode("cp1252")
    long_lines = [
        (idx, len(line), line)
        for idx, line in enumerate(out.splitlines(), start=1)
        if len(line) > 80
    ]
    assert not long_lines, f"lines wider than 80 columns: {long_lines}"


def test_demo_writes_nothing_outside_temp_and_removes_it(tmp_path, monkeypatch, capsys):
    _block_sockets(monkeypatch)
    work = tmp_path / "work"
    fake_home = tmp_path / "home"
    fake_tmp = tmp_path / "tmp"
    for folder in (work, fake_home, fake_tmp):
        folder.mkdir()

    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(fake_home / ".cache"))
    monkeypatch.setenv("TMPDIR", str(fake_tmp))
    monkeypatch.setenv("TEMP", str(fake_tmp))
    monkeypatch.setenv("TMP", str(fake_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 0
    assert err == ""
    assert "result/join-fanout" in out
    assert list(work.iterdir()) == []
    assert list(fake_home.iterdir()) == []
    assert list(fake_tmp.iterdir()) == []


def test_demo_keep_creates_and_retains_temp_folder(tmp_path, monkeypatch, capsys):
    _block_sockets(monkeypatch)
    work = tmp_path / "work"
    fake_tmp = tmp_path / "tmp"
    work.mkdir()
    fake_tmp.mkdir()

    monkeypatch.chdir(work)
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    code = cli.main(["demo", "--keep"])
    out, err = capsys.readouterr()

    assert code == 0
    assert err == ""
    assert "A small shop in a new folder:" in out
    assert "in a temporary folder" not in out
    match = re.search(r"^Kept demo folder: (.+)$", out, flags=re.MULTILINE)
    assert match, f"missing kept folder line in output:\n{out}"
    kept = Path(match.group(1).strip())
    assert kept.is_dir()
    assert kept.parent.resolve() == fake_tmp.resolve()
    assert (kept / "DATA.md").is_file()
    assert (kept / "data" / "shop.sqlite").is_file()
    assert (kept / "planted.sql").is_file()
    assert (kept / "fixed.sql").is_file()
    assert (kept / ".truequery" / "evidence.jsonl").is_file()
    assert list(work.iterdir()) == []


def test_demo_keep_explicit_folder_and_refuses_non_empty(
    tmp_path, monkeypatch, capsys
):
    _block_sockets(monkeypatch)
    target = tmp_path / "my-demo"

    code = cli.main(["demo", "--keep", str(target)])
    out, err = capsys.readouterr()

    assert code == 0
    assert err == ""
    assert "A small shop in a new folder:" in out
    assert "in a temporary folder" not in out
    assert f"Kept demo folder: {target.resolve()}" in out
    assert (target / "DATA.md").is_file()
    assert (target / "data" / "shop.sqlite").is_file()
    assert (target / "planted.sql").is_file()
    assert (target / "fixed.sql").is_file()

    # Running again into the now non-empty folder must fail cleanly with exit 2.
    code2 = cli.main(["demo", "--keep", str(target)])
    out2, err2 = capsys.readouterr()
    assert code2 == 2
    assert out2 == ""
    assert "not an empty folder" in err2


def test_demo_ctrl_c_stops_immediately_and_cleans_up(tmp_path, monkeypatch, capsys):
    """B2: if verify returns 130 (Ctrl-C), stop at once, return 130, and
    never print the 'caught' summary or run step 2."""
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    calls: list[str] = []

    def fake_verify(project_root: Path, query_file: str):
        calls.append(query_file)
        return 130, "", "truequery: stopped\n"

    monkeypatch.setattr(runner, "_run_verify_query", fake_verify)

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 130
    assert calls == ["planted.sql"]
    assert "caught" not in out.lower()
    assert "Temporary folder removed." not in out
    assert "truequery: stopped" in err
    assert list(fake_tmp.iterdir()) == []


def test_demo_ctrl_c_on_step_two_stops_and_cleans_up(tmp_path, monkeypatch, capsys):
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    def fake_verify(project_root: Path, query_file: str):
        if query_file == "planted.sql":
            return 1, "[result/join-fanout]\n", ""
        return 130, "", "truequery: stopped\n"

    monkeypatch.setattr(runner, "_run_verify_query", fake_verify)

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 130
    assert "caught" not in out.lower()
    assert "truequery: stopped" in err
    assert list(fake_tmp.iterdir()) == []


def test_demo_regression_does_not_claim_catch(tmp_path, monkeypatch, capsys):
    """B2: if planted.sql returns 0 with no finding, never claim a catch."""
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    def fake_verify(project_root: Path, query_file: str):
        if query_file == "planted.sql":
            return 0, "TrueQuery receipt\nFound no result findings by the checks that ran\n", ""
        return 0, "TrueQuery receipt\nFound no result findings by the checks that ran\n", ""

    monkeypatch.setattr(runner, "_run_verify_query", fake_verify)

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 1
    assert "TrueQuery caught" not in out
    assert "Demo check did not match expected results:" in out
    assert "expected planted.sql to exit 1 with [result/join-fanout]" in err
    assert list(fake_tmp.iterdir()) == []


def test_demo_reports_folder_when_temp_removal_fails(tmp_path, monkeypatch, capsys):
    """Item 3: print 'Temporary folder removed.' only when removal succeeded."""
    _block_sockets(monkeypatch)
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    real_rmtree = shutil.rmtree
    blocked_dirs: list[Path] = []

    def fail_rmtree(path, *args, **kwargs):
        if "truequery-demo-env-" in str(path):
            return real_rmtree(path, *args, **kwargs)
        blocked_dirs.append(Path(path))
        raise PermissionError("simulated Windows file lock")

    monkeypatch.setattr(runner.shutil, "rmtree", fail_rmtree)
    try:
        code = cli.main(["demo"])
        out, err = capsys.readouterr()
        assert code == 0
        assert "Temporary folder removed." not in out
        assert "Could not remove temporary folder" in err
        assert blocked_dirs and str(blocked_dirs[0]) in err
        assert blocked_dirs[0].exists()
    finally:
        for d in blocked_dirs:
            if d.exists():
                real_rmtree(d, ignore_errors=True)


def test_demo_plain_error_when_temp_dir_unwritable(monkeypatch, capsys):
    """Item 9: no traceback if no writable temporary directory exists."""

    def fail_mkdtemp(*args, **kwargs):
        raise FileNotFoundError("No usable temporary directory found")

    monkeypatch.setattr(runner.tempfile, "mkdtemp", fail_mkdtemp)

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 2
    assert out == ""
    assert "truequery demo:" in err
    assert "Traceback" not in err


def test_demo_ctrl_c_with_keep_reports_kept_folder(tmp_path, monkeypatch, capsys):
    """Round 2 nit: Ctrl-C with `--keep` and no folder name prints where the
    kept folder is so the user can find or remove it."""
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    def fake_verify(project_root: Path, query_file: str):
        return 130, "", "truequery: stopped\n"

    monkeypatch.setattr(runner, "_run_verify_query", fake_verify)

    code = cli.main(["demo", "--keep"])
    out, err = capsys.readouterr()

    assert code == 130
    assert "caught" not in out.lower()
    assert "Kept demo folder:" in err
    kept = list(fake_tmp.iterdir())
    assert len(kept) == 1 and str(kept[0].resolve()) in err


def test_demo_plain_error_when_cwd_deleted(tmp_path, monkeypatch, capsys):
    """Item 9 + Round 2 CI: no traceback and no temp folder left behind if the
    working directory was removed."""
    fake_tmp = tmp_path / "tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(fake_tmp))

    def fail_getcwd():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(runner.os, "getcwd", fail_getcwd)

    code = cli.main(["demo"])
    out, err = capsys.readouterr()

    assert code == 2
    assert out == ""
    assert "truequery demo:" in err
    assert "current working folder" in err
    assert "Traceback" not in err
    assert list(fake_tmp.iterdir()) == []


def test_demo_help_has_description(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["demo", "--help"])
    assert excinfo.value.code == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert "offline SQLite shop" in out
    assert "--keep" in out


def test_demo_workflow_is_cross_platform_and_pinned():
    """B1 + items 4 & 5: demo.yml sets shell: bash for heredoc, concurrency,
    pins build/uv, and forces uv to download a managed Python on fresh runs."""
    wf_path = REPO / ".github" / "workflows" / "demo.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))

    assert "concurrency" in wf
    assert "demo-" in wf["concurrency"]["group"]
    steps = wf["jobs"]["fresh-machine"]["steps"]

    build_step = next(s for s in steps if "Build wheel" in s.get("name", ""))
    uv_step = next(s for s in steps if "Install uv" in s.get("name", ""))
    run_step = next(s for s in steps if "cold cache" in s.get("name", ""))

    assert "build==" in build_step["run"]
    assert "uv==" in uv_step["run"]
    assert run_step.get("shell") == "bash"
    assert "UV_PYTHON_PREFERENCE" in run_step["run"]
    assert "only-managed" in run_step["run"]
    assert "UV_PYTHON_INSTALL_DIR" in run_step["run"]


def test_demo_ignores_broken_user_config_and_never_imports_optional_extras(tmp_path):
    """Subprocess check: broken user config cannot break `truequery demo`, and
    the demo never imports duckdb, psycopg, pymysql or network clients."""
    empty_cwd = tmp_path / "cwd"
    bad_xdg = tmp_path / "bad_xdg"
    (bad_xdg / "truequery").mkdir(parents=True)
    (bad_xdg / "truequery" / "config.yaml").write_text(
        ":::not valid yaml:::\n", encoding="utf-8"
    )
    empty_cwd.mkdir()

    script = f"""
import socket, sys
def _deny(*a, **kw):
    raise RuntimeError("offline violation")
socket.socket.connect = _deny
socket.socket.connect_ex = _deny
socket.create_connection = _deny
socket.getaddrinfo = _deny
# Verify the guard really triggers if anything attempts to open a socket.
try:
    socket.create_connection(("127.0.0.1", 80))
    raise SystemExit("network guard failed to block create_connection")
except RuntimeError as exc:
    assert "offline violation" in str(exc)
s = socket.socket()
try:
    try:
        s.connect(("127.0.0.1", 80))
        raise SystemExit("network guard failed to block socket.connect")
    except RuntimeError as exc:
        assert "offline violation" in str(exc)
finally:
    s.close()

sys.path.insert(0, {SRC!r})
from truequery.cli import main
rc = main(["demo"])
forbidden = ("duckdb", "psycopg", "psycopg2", "pymysql")
hits = [m for m in sys.modules if any(m == f or m.startswith(f + ".") for f in forbidden)]
assert not hits, f"forbidden modules loaded: {{hits}}"
sys.exit(rc)
"""
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(bad_xdg)
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "result/join-fanout" in proc.stdout
    assert "TrueQuery receipt" in proc.stdout
    assert list(empty_cwd.iterdir()) == []
