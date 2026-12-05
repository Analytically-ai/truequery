"""A small project for the answer-check tests: tracks (`elevation` NULL in
every row), members (`gender` holds 'F'/'M', `email` is pii), visits, and a
view. Built as SQLite and DuckDB files with connections in DATA.md."""

from __future__ import annotations

import sqlite3
from pathlib import Path

DDL = [
    "CREATE TABLE tracks (track_id INTEGER PRIMARY KEY, name TEXT, "
    "country TEXT, elevation INTEGER)",
    "CREATE TABLE members (member_id INTEGER PRIMARY KEY, gender TEXT, "
    "status TEXT, email TEXT, city TEXT)",
    "CREATE TABLE visits (visit_id INTEGER PRIMARY KEY, member_id INTEGER, "
    "track_id INTEGER, kind TEXT, amount INTEGER)",
    "CREATE VIEW member_view AS SELECT member_id, gender, status FROM members",
]
COUNTRIES = ["Norway", "Chile", "Japan", "Kenya"]
STATUSES = ["Active", "Paused", "Closed"]


def rows():
    tracks = [(i, f"track {i}", COUNTRIES[i % 4], None) for i in range(1, 13)]
    members = [(i, "F" if i % 2 else "M", STATUSES[i % 3],
                f"person{i}@example.org", "Oslo" if i % 5 else "Lima")
               for i in range(1, 41)]
    visits = [(i, 1 + i % 40, 1 + i % 12, "race" if i % 4 else "practice",
               10 * (i % 7)) for i in range(1, 101)]
    return {"tracks": tracks, "members": members, "visits": visits}


DATA_MD = """# answers

```tq-config
version: 1
stack: plain
connections:
  duck: {{kind: duckdb, path: data/a.duckdb}}
  lite: {{kind: sqlite, path: data/a.sqlite}}
  pg: {{kind: postgres, dsn_env: TRUEQUERY_TEST_PG}}
default_connection: {default}
```
"""

CONTRACT = """version: 2
dataset: members
table: members
grain: one row per member
keys: [member_id]
columns:
  member_id: {type: integer}
  email: {type: string, pii: true}
"""


def statements():
    out = list(DDL)
    for table, data in rows().items():
        for row in data:
            vals = ", ".join("NULL" if v is None else
                             (f"'{v}'" if isinstance(v, str) else str(v))
                             for v in row)
            out.append(f"INSERT INTO {table} VALUES ({vals})")
    return out


def make(root: Path, default: str = "lite", duck: bool = True) -> Path:
    (root / "data").mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(root / "data" / "a.sqlite")
    for stmt in statements():
        con.execute(stmt)
    con.commit()
    con.close()
    if duck:
        import duckdb
        dcon = duckdb.connect(str(root / "data" / "a.duckdb"))
        for stmt in statements():
            dcon.execute(stmt)
        dcon.close()
    (root / "DATA.md").write_text(DATA_MD.format(default=default),
                                  encoding="utf-8")
    (root / "contracts").mkdir(exist_ok=True)
    (root / "contracts" / "members.yml").write_text(CONTRACT, encoding="utf-8")
    return root
