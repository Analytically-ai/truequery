"""A throwaway MySQL shop for the `test_mysql_*` tests.

From the admin DSN in `TRUEQUERY_TEST_MYSQL_DSN` (skipped when unset), it
makes its own database (`tqtest<hex>`: no underscore, which GRANT would
read as a wildcard), the shop tables, and one user per case, mirroring
`cc_wkdir/tools/mysql_fixture.py`:

    super      the admin itself (must be refused)
    ro         SELECT, SHOW VIEW only (accepted)
    dbwrite    INSERT, UPDATE, DELETE on the database
    tblwrite   INSERT on orders (table level)
    colwrite   UPDATE (status) on orders (column level)
    global     DELETE on *.*
    defrole    INSERT, UPDATE on orders through its default role
    nested     the same through a role granted that role
    inactive   that role granted but not a default role
    file       FILE
    temp       CREATE TEMPORARY TABLES
    exec       EXECUTE
    lock       LOCK TABLES
    process    PROCESS
    grantopt   SELECT … WITH GRANT OPTION
    event      EVENT
    trigger    TRIGGER
    admin      SYSTEM_VARIABLES_ADMIN
    allread    SELECT on *.* (reads mysql.user and performance_schema)
    sysread    SELECT on mysql.user only

Everything is dropped at the end. Names carry a random suffix, so two runs
against one server don't collide.
"""

from __future__ import annotations

import importlib.util
import os
import secrets
from pathlib import Path
from urllib.parse import quote

import pytest

DSN_VAR = "TRUEQUERY_TEST_MYSQL_DSN"
SEED_PATH = Path(__file__).parent / "fixtures" / "db" / "shop_seed.py"
_spec = importlib.util.spec_from_file_location("shop_seed_mysql", SEED_PATH)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

# user: grants beyond SELECT on the database ({db}, {u}, {writer}, {outer})
GRANTS = {
    "ro": ["GRANT SHOW VIEW ON {db}.* TO {u}"],
    "dbwrite": ["GRANT INSERT, UPDATE, DELETE ON {db}.* TO {u}"],
    "tblwrite": ["GRANT INSERT ON {db}.orders TO {u}"],
    "colwrite": ["GRANT UPDATE (status) ON {db}.orders TO {u}"],
    "global": ["GRANT DELETE ON *.* TO {u}"],
    "defrole": ["GRANT {writer} TO {u}", "SET DEFAULT ROLE {writer} TO {u}"],
    "nested": ["GRANT {outer} TO {u}", "SET DEFAULT ROLE {outer} TO {u}"],
    "inactive": ["GRANT {writer} TO {u}"],
    "file": ["GRANT FILE ON *.* TO {u}"],
    "temp": ["GRANT CREATE TEMPORARY TABLES ON {db}.* TO {u}"],
    "exec": ["GRANT EXECUTE ON {db}.* TO {u}"],
    "lock": ["GRANT LOCK TABLES ON {db}.* TO {u}"],
    "process": ["GRANT PROCESS ON *.* TO {u}"],
    "grantopt": ["GRANT SELECT ON {db}.* TO {u} WITH GRANT OPTION"],
    "event": ["GRANT EVENT ON {db}.* TO {u}"],
    "trigger": ["GRANT TRIGGER ON {db}.* TO {u}"],
    "admin": ["GRANT SYSTEM_VARIABLES_ADMIN ON *.* TO {u}"],
    "allread": ["GRANT SELECT ON *.* TO {u}"],
    "sysread": ["GRANT SELECT ON mysql.user TO {u}"],
}
USERS = tuple(GRANTS)

# A table with real MySQL types, for init --from-db and verify --schema.
EXTRA_DDL = [
    "CREATE TABLE {db}.customers (id BIGINT PRIMARY KEY, "
    "email VARCHAR(255) NOT NULL UNIQUE, signed_up TIMESTAMP NOT NULL, "
    "last_seen DATETIME NULL, credit DECIMAL(10,2));",
    "INSERT INTO {db}.customers VALUES "
    "(1, 'ann@example.com', '2025-01-03 09:00:00', '2025-03-01 10:00:00', 10.5), "
    "(2, 'bob@example.com', '2025-01-05 18:30:00', NULL, 0);",
    # 1,000 rows: three of them cross-joined run for many seconds.
    "CREATE TABLE {db}.numbers (n INT PRIMARY KEY);",
    "INSERT INTO {db}.numbers WITH RECURSIVE r(n) AS (SELECT 0 UNION ALL "
    "SELECT n + 1 FROM r WHERE n < 999) SELECT n FROM r;",
]
SLOW_SQL = ("SELECT COUNT(*) AS n FROM numbers a, numbers b, numbers c "
            "WHERE a.n + b.n * c.n >= 0")


def mysql_ddl(db: str) -> list[str]:
    """shop_seed's portable DDL in database `db`, with TEXT as
    VARCHAR(255): MySQL can't key a TEXT column without a prefix length."""
    return [s.replace(" TEXT", " VARCHAR(255)") for s in S.ddl(db)]


def pymysql_or_skip():
    if not os.environ.get(DSN_VAR):
        pytest.skip(f"{DSN_VAR} isn't set (no test MySQL)")
    return pytest.importorskip("pymysql")


class Shop:
    def __init__(self) -> None:
        self._pymysql = pymysql_or_skip()
        from truequery.adapters.mysql import parse_dsn
        self.admin = os.environ[DSN_VAR]
        self._admin_params = parse_dsn(self.admin)
        self._admin_params.pop("database", None)
        self.suffix = secrets.token_hex(4)
        self.db = f"tqtest{self.suffix}"
        self.user = {u: f"tqt_{u}_{self.suffix}" for u in USERS}
        self.writer = f"tqt_writer_{self.suffix}"
        self.outer = f"tqt_outer_{self.suffix}"
        self._pw = {u: secrets.token_hex(12) for u in USERS}
        sql = ["SET time_zone = '+00:00'", f"CREATE DATABASE {self.db}"]
        sql += [s.rstrip(";") for s in mysql_ddl(self.db)]
        sql += [s.format(db=self.db).rstrip(";") for s in EXTRA_DDL]
        sql += [f"CREATE ROLE {self.writer}, {self.outer}",
                f"GRANT SELECT, INSERT, UPDATE ON {self.db}.orders TO {self.writer}",
                f"GRANT {self.writer} TO {self.outer}"]
        for u, extra in GRANTS.items():
            q = f"'{self.user[u]}'@'%'"
            sql.append(f"CREATE USER {q} IDENTIFIED BY '{self._pw[u]}'")
            sql.append(f"GRANT SELECT ON {self.db}.* TO {q}")
            sql += [g.format(db=self.db, u=q, writer=self.writer,
                             outer=self.outer) for g in extra]
        self.run_admin(sql)

    def _admin(self, database: str | None = None):
        params = dict(self._admin_params)
        if database:
            params["database"] = database
        return self._pymysql.connect(autocommit=True, **params)

    def run_admin(self, statements, database: str | None = None) -> list:
        out = []
        con = self._admin(database)
        try:
            with con.cursor() as cur:
                for stmt in statements:
                    cur.execute(stmt)
                    out.append(cur.fetchall() if cur.description else None)
        finally:
            con.close()
        return out

    def dsn(self, who: str) -> str:
        p = self._admin_params
        host = p.get("host", "127.0.0.1")
        port = p.get("port", 3306)
        if who == "super":
            user, pw = p["user"], p.get("password", "")
        else:
            user, pw = self.user[who], self._pw[who]
        return (f"mysql://{quote(user, safe='')}:{quote(pw, safe='')}@"
                f"{host}:{port}/{self.db}")

    def drop(self) -> None:
        names = [f"'{n}'@'%'" for n in self.user.values()]
        self.run_admin([f"DROP DATABASE IF EXISTS {self.db}",
                        f"DROP USER IF EXISTS {', '.join(names)}",
                        f"DROP ROLE IF EXISTS {self.writer}, {self.outer}"])


DATA_MD = """# DATA.md

```tq-config
connections:
  shop_my: {{kind: mysql, dsn_env: {env}{extra}}}
```
"""


def write_project(root: Path, env: str = "TQ_SHOP_MYSQL_DSN",
                  extra: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "DATA.md").write_text(DATA_MD.format(env=env, extra=extra),
                                  encoding="utf-8")
    return root
