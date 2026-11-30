"""A throwaway Postgres shop for the `test_postgres_*` tests.

From the superuser DSN in `TRUEQUERY_TEST_PG_DSN` (skipped when unset), it
makes its own database, schema `shop` and six roles, mirroring
`cc_wkdir/tools/db_fixtures.py`:

    super      the superuser itself (must be refused)
    ro         SELECT only (accepted)
    member     SELECT, plus INSERT/UPDATE on orders through a group role
    create     SELECT, plus CREATE on schema shop
    wad        SELECT, plus pg_write_all_data
    bypassrls  SELECT, plus BYPASSRLS

Everything is dropped at the end. Role names carry a random suffix, so
two runs against one server don't collide.
"""

from __future__ import annotations

import importlib.util
import os
import secrets
from pathlib import Path

import pytest

DSN_VAR = "TRUEQUERY_TEST_PG_DSN"
SEED_PATH = Path(__file__).parent / "fixtures" / "db" / "shop_seed.py"
_spec = importlib.util.spec_from_file_location("shop_seed_pg", SEED_PATH)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

ROLES = ("ro", "member", "create", "wad", "bypassrls")
# A table with real Postgres types, for init --from-db and verify --schema.
EXTRA_DDL = [
    "CREATE TABLE shop.customers (id bigint PRIMARY KEY, "
    "email text NOT NULL UNIQUE, signed_up timestamptz NOT NULL, "
    "last_seen timestamp, credit numeric(10,2));",
    "INSERT INTO shop.customers VALUES "
    "(1, 'ann@example.com', '2025-01-03 09:00:00+00', '2025-03-01 10:00', 10.5), "
    "(2, 'bob@example.com', '2025-01-05 18:30:00+00', NULL, 0);",
]


def psycopg_or_skip():
    if not os.environ.get(DSN_VAR):
        pytest.skip(f"{DSN_VAR} isn't set (no test Postgres)")
    return pytest.importorskip("psycopg")


class Shop:
    def __init__(self) -> None:
        psycopg = psycopg_or_skip()
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        self._psycopg = psycopg
        self.admin = os.environ[DSN_VAR]
        self.suffix = secrets.token_hex(4)
        self.db = f"tq_test_{self.suffix}"
        self.role = {r: f"tqt_{r}_{self.suffix}" for r in ROLES}
        self.writers = f"tqt_writers_{self.suffix}"
        self._pw = {r: secrets.token_hex(12) for r in ROLES}
        base = conninfo_to_dict(self.admin)
        self._make = make_conninfo
        self._base = base
        with psycopg.connect(self.admin, autocommit=True) as con:
            con.execute(f'CREATE DATABASE "{self.db}"')
        self.super_dsn = make_conninfo(self.admin, dbname=self.db)
        r = self.role
        sql = ["CREATE SCHEMA shop;"] + S.ddl("shop") + EXTRA_DDL + [
            f"CREATE ROLE {self.writers} NOLOGIN;",
            f"GRANT USAGE ON SCHEMA shop TO {self.writers};",
            f"GRANT SELECT, INSERT, UPDATE ON shop.orders TO {self.writers};",
            f"CREATE ROLE {r['ro']} LOGIN PASSWORD '{self._pw['ro']}';",
            f"CREATE ROLE {r['member']} LOGIN PASSWORD '{self._pw['member']}' "
            f"IN ROLE {self.writers};",
            f"CREATE ROLE {r['create']} LOGIN PASSWORD '{self._pw['create']}';",
            f"CREATE ROLE {r['wad']} LOGIN PASSWORD '{self._pw['wad']}' "
            "IN ROLE pg_write_all_data;",
            f"CREATE ROLE {r['bypassrls']} LOGIN BYPASSRLS PASSWORD "
            f"'{self._pw['bypassrls']}';",
            f"GRANT CREATE ON SCHEMA shop TO {r['create']};",
        ]
        for name in r.values():
            sql += [f'GRANT CONNECT ON DATABASE "{self.db}" TO {name};',
                    f"GRANT USAGE ON SCHEMA shop TO {name};",
                    f"GRANT SELECT ON ALL TABLES IN SCHEMA shop TO {name};"]
        self.run_admin(sql)

    def dsn(self, who: str) -> str:
        if who == "super":
            return self.super_dsn
        return self._make(self.admin, dbname=self.db, user=self.role[who],
                          password=self._pw[who])

    def run_admin(self, statements) -> None:
        with self._psycopg.connect(self.super_dsn, autocommit=True) as con:
            for stmt in statements:
                con.execute(stmt)

    def drop(self) -> None:
        with self._psycopg.connect(self.admin, autocommit=True) as con:
            con.execute(f'DROP DATABASE IF EXISTS "{self.db}" WITH (FORCE)')
            for name in list(self.role.values()) + [self.writers]:
                con.execute(f"DROP ROLE IF EXISTS {name}")


DATA_MD = """# DATA.md

```tq-config
connections:
  shop_pg: {{kind: postgres, dsn_env: {env}{extra}}}
```
"""


def write_project(root: Path, env: str = "TQ_SHOP_DSN", extra: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "DATA.md").write_text(DATA_MD.format(env=env, extra=extra),
                                  encoding="utf-8")
    return root
