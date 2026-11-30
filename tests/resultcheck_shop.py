"""Shared fixture for the result-check tests: the A1a fixture shop
(tests/fixtures/db/shop_seed.py) as a project with SQLite and DuckDB files
and connections in DATA.md."""

from __future__ import annotations

import importlib.util
import io
import json
import sqlite3
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from truequery import cli

SEED_PATH = Path(__file__).parent / "fixtures" / "db" / "shop_seed.py"
_spec = importlib.util.spec_from_file_location("shop_seed_rc", SEED_PATH)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

DATA_MD = """# shop

```tq-config
version: 1
stack: plain
connections:
  duck: {{kind: duckdb, path: data/shop.duckdb}}
  lite: {{kind: sqlite, path: data/shop.sqlite}}
  pg: {{kind: postgres, dsn_env: TRUEQUERY_TEST_PG}}
default_connection: {default}
{extra}```
"""


def make_shop(root: Path, default="duck", extra="", duck=True) -> Path:
    (root / "data").mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(root / "data" / "shop.sqlite")
    for stmt in S.ddl():
        con.execute(stmt)
    con.commit()
    con.close()
    if duck:
        import duckdb
        dcon = duckdb.connect(str(root / "data" / "shop.duckdb"))
        for stmt in S.ddl():
            dcon.execute(stmt)
        dcon.close()
    write_data_md(root, default, extra)
    return root


def write_data_md(root: Path, default="duck", extra="") -> None:
    (root / "DATA.md").write_text(DATA_MD.format(default=default, extra=extra),
                                  encoding="utf-8")


def run_cli(argv, monkeypatch, root: Path, stdin: str | None = None):
    monkeypatch.chdir(root)
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def verify_json(argv, monkeypatch, root):
    code, out, err = run_cli(["verify", *argv, "--json"], monkeypatch, root)
    return code, json.loads(out), err


def by_rule(doc, rule):
    return [c for c in doc["result_checks"] if c["rule"] == rule]
