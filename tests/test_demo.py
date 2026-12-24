"""Tests for `truequery demo` (offline SQLite demo)."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from truequery import cli

REPO = Path(__file__).resolve().parent.parent
SRC = str(REPO / "plugin" / "engine" / "src")


def _block_sockets(monkeypatch) -> None:
    def _deny(*args, **kwargs):
        raise AssertionError(
            f"offline violation: attempted network call with args={args!r}"
        )

    monkeypatch.setattr(socket, "socket", _deny)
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
    assert "result/join-fanout" in out
    assert "TrueQuery receipt" in out
    assert "no result findings by the checks that ran" in out
    # Planted inflated numbers and fixed numbers both appear.
    assert "440" in out and "400" in out and "190" in out
    assert "200" in out and "120" in out and "90" in out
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
socket.socket = _deny
socket.create_connection = _deny
socket.getaddrinfo = _deny
sys.path.insert(0, {SRC!r})
from truequery.cli import main
rc = main(["demo"])
forbidden = ("duckdb", "psycopg", "psycopg2", "pymysql", "urllib.request", "http.client", "ssl")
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
