"""PIVOT is refused at any depth. UNPIVOT still runs."""

from __future__ import annotations

import json
import os

import pytest

from truequery import cli
from truequery.adapters import sql_gate

EMAILS = ("alice.smith@example.com", "bob.jones@example.com")

PIVOTS = [
    "SELECT * FROM (PIVOT users ON email USING count(*))",
    "WITH p AS (PIVOT users ON email USING count(*)) SELECT * FROM p",
    "SELECT * FROM (SELECT * FROM (PIVOT users ON email USING max(n) GROUP BY id))",
    "SELECT * FROM users PIVOT (count(*) FOR email IN ('a', 'b'))",
    "SELECT * FROM (FROM users PIVOT (count(*) FOR email IN ('a')))",
    "SELECT * FROM (PIVOT_WIDER users ON email USING count(*))",
    "SELECT 1 AS x UNION ALL SELECT n FROM (PIVOT users ON email USING count(*)) p",
    "PIVOT users ON email USING count(*)",
]


@pytest.mark.parametrize("sql", PIVOTS)
def test_pivot_is_refused_anywhere(sql):
    gate = sql_gate.check_readonly(sql, "duckdb")
    assert not gate.ok and gate.reason == sql_gate._PIVOT_REFUSED, gate


@pytest.mark.parametrize("sql", [
    "SELECT * FROM (UNPIVOT t ON a, b INTO NAME k VALUE v)",
    "SELECT * FROM t UNPIVOT (v FOR k IN (a, b))",
    "SELECT pivot FROM t",
    "SELECT 'PIVOT users ON email' AS note",
])
def test_unpivot_and_the_word_still_run(sql):
    assert sql_gate.check_readonly(sql, "duckdb").ok


def test_the_reason_says_what_to_write_instead():
    assert "SUM(CASE WHEN" in sql_gate._PIVOT_REFUSED
    assert "FILTER (WHERE" in sql_gate._PIVOT_REFUSED


@pytest.fixture
def shop(tmp_path, monkeypatch):
    duckdb = pytest.importorskip("duckdb")
    (tmp_path / "data").mkdir()
    con = duckdb.connect(str(tmp_path / "data" / "shop.duckdb"))
    con.execute("CREATE TABLE users (id INT, email VARCHAR, n INT)")
    con.execute("INSERT INTO users VALUES (1, ?, NULL), (2, ?, NULL)", list(EMAILS))
    con.close()
    (tmp_path / "DATA.md").write_text(
        "# shop\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        "  duck: {kind: duckdb, path: data/shop.duckdb}\ndefault_connection: duck\n"
        "```\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _everything(root):
    text = ""
    for folder, _, files in os.walk(root / ".truequery"):
        for name in files:
            with open(os.path.join(folder, name), encoding="utf-8",
                      errors="replace") as f:
                text += f.read()
    return text


@pytest.mark.parametrize("extra", [[], ["--json", "--rows"]])
def test_verify_query_says_what_to_write_instead(shop, capsys, extra):
    (shop / "q.sql").write_text(
        "SELECT * FROM (PIVOT users ON email USING max(n) GROUP BY id)\n",
        encoding="utf-8")
    code = cli.main(["verify", "--query", "q.sql", *extra])
    out, err = capsys.readouterr()
    assert code != 0
    assert "PIVOT isn't supported" in out + err
    for email in EMAILS:
        assert email not in out + err + _everything(shop)
    if extra and out.strip():
        json.loads(out)   # still JSON
