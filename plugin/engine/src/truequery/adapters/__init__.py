"""Read-only database adapters (0.3).

Only commands that read a database import this package, and they import it
inside the function that needs it: the checker, the hooks and the MCP
server never load it (`tests/test_offline_guards.py`).

- `base`: the frozen interface (`DatabaseAdapter`, `QueryResult`, …);
- `sql_gate`: only one read-only statement gets through;
- `errors`: driver errors with no data in them;
- `sqlite`, `duckdb`: local adapters over `verify`'s read-only openers;
- `postgres`: psycopg 3, with the role check on every connect;
- `mysql`: PyMySQL, with the user check (grants and roles) on every connect;
- `dbt_profiles`: a Postgres connection from dbt's profiles.yml, no Jinja.
"""

from __future__ import annotations

import os

from truequery.adapters.base import DatabaseAdapter
from truequery.adapters.errors import AdapterError

LOCAL_KINDS = ("sqlite", "duckdb")


def resolve_local_path(project_root: str, rel_path: str) -> str:
    """The real path of a connection's `path`, under the project, by
    `verify`'s rules: no absolute path, `~` or `..`, and no link that leads
    out of the project."""
    from truequery import verify
    real_root = os.path.realpath(project_root)
    real = verify.resolve_path_within_base(rel_path, real_root)
    if real is None:
        raise AdapterError(
            "the connection's path must stay inside the project (no "
            "absolute path, ~, .. or link that leads out)")
    return real


def connect(project_root: str, name: str, connections: dict, *,
            timeout_ms: int | None = None) -> DatabaseAdapter:
    """Open the connection `name` from `DATA.md`'s validated `connections:`
    (`project.load_config`): SQLite, DuckDB, Postgres or MySQL.
    `timeout_ms` is the session's statement timeout on Postgres and MySQL
    (local files ignore it)."""
    spec = (connections or {}).get(name)
    if not isinstance(spec, dict):
        raise AdapterError(
            "no such connection in DATA.md (declare it under `connections:`)")
    kind = spec.get("kind")
    if kind == "postgres":
        # Connects, then refuses a role that can write (unless the
        # connection says `allow_write_role: true`).
        from truequery.adapters.postgres import open_connection
        # `timeout_ms` also caps the session's own statements (the role
        # check); each query still sets its own.
        return open_connection(name, spec, **(
            {"timeout_ms": timeout_ms} if timeout_ms else {}))
    if kind == "mysql":
        # Connects, then refuses a user that can write, directly or through
        # any of its roles (unless `allow_write_role: true`).
        from truequery.adapters.mysql import open_connection as open_mysql
        return open_mysql(name, spec, **(
            {"timeout_ms": timeout_ms} if timeout_ms else {}))
    if kind not in LOCAL_KINDS:
        raise AdapterError(
            f"this version of TrueQuery can't open {kind} connections yet")
    path = resolve_local_path(project_root, spec["path"])
    if kind == "sqlite":
        from truequery.adapters.sqlite import SQLiteAdapter
        return SQLiteAdapter(path, connection_name=name)
    from truequery.adapters.duckdb import DuckDBAdapter
    return DuckDBAdapter(path, connection_name=name)
