"""Output in an encoding that lacks a letter, as piped output on Windows often is."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[1] / "plugin" / "engine" / "src")


@pytest.fixture
def shop(tmp_path):
    db = sqlite3.connect(tmp_path / "shop.db")
    db.execute('CREATE TABLE "\u8868" (id INTEGER PRIMARY KEY, name TEXT)')
    db.execute('INSERT INTO "\u8868" VALUES (1, \'caf\u00e9 \u8868\')')
    db.commit()
    db.close()
    (tmp_path / "DATA.md").write_text(
        "# DATA\n\n```tq-config\nconnections:\n  shop:\n    kind: sqlite\n"
        "    path: shop.db\n```\n", encoding="utf-8")
    (tmp_path / "good.sql").write_text('SELECT id, name FROM "\u8868"\n', encoding="utf-8")
    (tmp_path / "empty.sql").write_text(
        "SELECT SUM(id) AS total FROM \"\u8868\" WHERE name = '\u8868'\n", encoding="utf-8")
    return tmp_path


def run(root, encoding, *args):
    env = {**os.environ, "PYTHONPATH": SRC, "PYTHONIOENCODING": encoding,
           "XDG_CACHE_HOME": str(root / "cache"), "XDG_CONFIG_HOME": str(root / "config")}
    env.pop("PYTHONUTF8", None)
    return subprocess.run([sys.executable, "-m", "truequery.cli", *args], cwd=root, env=env,
                          capture_output=True, timeout=120)


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
@pytest.mark.parametrize("args, code", [
    (("verify", "--query", "good.sql", "--connection", "shop"), 0),
    (("verify", "--query", "empty.sql", "--connection", "shop"), 1),
    (("review", "."), 0),
    (("init", "--from-db", "shop"), 0),
])
def test_a_letter_the_encoding_lacks_doesnt_end_the_command(shop, encoding, args, code):
    got = run(shop, encoding, *args)
    assert b"Traceback" not in got.stderr
    assert got.returncode == code
    assert b"\\u8868" in got.stdout + got.stderr


def test_letters_the_encoding_has_stay_as_they_are(shop):
    args = ("verify", "--query", "good.sql", "--connection", "shop")
    assert "caf\u00e9 \\u8868".encode("cp1252") in run(shop, "cp1252", *args).stdout
    assert "caf\u00e9 \u8868".encode("utf-8") in run(shop, "utf-8", *args).stdout


def test_a_stream_that_cant_be_changed_is_left_alone(monkeypatch):
    from truequery import cli

    class Plain:
        errors = "strict"

    monkeypatch.setattr(sys, "stdout", Plain())
    monkeypatch.setattr(sys, "stderr", None)
    cli._never_fail_to_print()


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8"])
def test_the_parsers_own_warnings_stay_out_of_the_output(tmp_path, encoding):
    (tmp_path / "cmd.sql").write_text("CALL foo(1);\nSHOW TABLES;\n", encoding="utf-8")
    assert run(tmp_path, encoding, "review", "cmd.sql").stderr == b""
