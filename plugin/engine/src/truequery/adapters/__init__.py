"""Read-only database adapters (0.3).

Only commands that read a database import this package, and they import it
inside the function that needs it: the checker, the hooks and the MCP
server never load it (`tests/test_offline_guards.py`).

- `base`: the frozen interface (`DatabaseAdapter`, `QueryResult`, …);
- `catalog`: foreign keys and views, for measuring (SQLite, MySQL);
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


def local_write_role_warning(name: str, kind) -> str:
    """One line for `allow_write_role: true` in DATA.md on a SQLite or
    DuckDB connection: there is no database user, so it changes nothing."""
    return (f"connection {name}: allow_write_role in DATA.md changes nothing "
            f"for a {kind} file (TrueQuery opens it read-only), so the line "
            "can be removed")


def data_md_write_role_text(project_root: str, name: str, kind) -> str:
    """The refusal for `allow_write_role: true` in DATA.md, on a connection
    with a database user to check (not SQLite or DuckDB)."""
    from truequery import settings
    head = (f"connection {name}: allow_write_role in DATA.md is no longer "
            "read, because DATA.md is shared with the project.")
    return (f"{head} If you want TrueQuery to use this user anyway, add it "
            f"to your own config ({settings.user_config_label()}): "
            f"{settings.write_role_snippet(project_root, name)}. Then remove "
            "the line from DATA.md.")


# For an agent (context's TABLES line, the MCP first line): the refusal
# says what the *user* may do, so say who decides. Only kinds with a
# database user to check are refused, so "role" is right here.
AGENT_WRITE_ROLE_NOTE = ("DATA.md says allow_write_role: true, which is no "
                         "longer read; only the person on this machine can "
                         "allow a database user that can write, in their own "
                         "config, so don't change it yourself: tell the user")


def write_role_fix(name: str, spec: dict, *, who: str = "role") -> str:
    """The last line of a refused role's message, for every kind with a role
    check: how the person (never DATA.md, never an agent) lets a local
    development database through. `spec["project_root"]` is set by
    `write_role_spec`; without it the folder is a placeholder."""
    from truequery import settings
    root = spec.get("project_root")
    snippet = (settings.write_role_snippet(root, name) if root else
               f"allow_write_role: {{<this project's folder>: [{name}]}}")
    return ("For a local development database only, you can let TrueQuery "
            f"use this {who} anyway in your own config "
            f"({settings.user_config_label()}), not DATA.md: {snippet}. "
            "TrueQuery still reads only, in a read-only transaction.")


def write_role_spec(project_root: str, name: str, spec: dict) -> dict:
    """`spec` with `allow_write_role` from the person's own config, never
    from DATA.md, and `project_root` for the refusal's fix. Raises
    ConfigRefused for `allow_write_role: true` in DATA.md, or a user config
    that can't be read, on every kind with a database user to check
    (Postgres, MySQL). SQLite and DuckDB files are opened
    read-only and have no user: the setting means nothing there, their
    user config isn't read (the hooks open only those), and DATA.md's
    `true` only leaves a warning that the adapter shows as a notice."""
    from truequery.adapters.errors import ConfigRefused
    kind = spec.get("kind")
    out = {k: v for k, v in spec.items()
           if k not in ("allow_write_role", "allow_write_role_in_data_md")}
    if kind in LOCAL_KINDS:
        if spec.get("allow_write_role_in_data_md"):
            out["notices"] = (local_write_role_warning(name, kind),)
        return out
    if spec.get("allow_write_role_in_data_md"):
        raise ConfigRefused(data_md_write_role_text(project_root, name, kind))
    from truequery import project as P
    from truequery import settings
    try:
        allowed = settings.write_role_allowed(project_root, name)
    except P.ConfigError as exc:
        raise ConfigRefused(
            f"connection {name}: your own config isn't valid: {exc}") from None
    out["allow_write_role"] = allowed
    out["project_root"] = os.path.realpath(project_root)
    return out


def no_such_connection(connections: dict | None) -> str:
    """Why a name isn't a connection, with the ones there are."""
    return "no such connection in DATA.md " + (
        f"(it has: {', '.join(sorted(map(str, connections)))})" if connections
        else "(declare it under `connections:`)")


def connect(project_root: str, name: str, connections: dict, *,
            timeout_ms: int | None = None) -> DatabaseAdapter:
    """Open the connection `name` from `DATA.md`'s validated `connections:`
    (`project.load_config`): SQLite, DuckDB, Postgres or MySQL.
    `timeout_ms` is the session's statement timeout on Postgres and MySQL
    (local files ignore it)."""
    spec = (connections or {}).get(name)
    if not isinstance(spec, dict):
        raise AdapterError(no_such_connection(connections))
    kind = spec.get("kind")
    spec = write_role_spec(project_root, name, spec)
    if kind == "postgres":
        # Connects, then refuses a role that can write (unless the
        # person's own config allows it for this project and connection).
        from truequery.adapters.postgres import open_connection
        # `timeout_ms` also caps the session's own statements (the role
        # check); each query still sets its own.
        return open_connection(name, spec, **(
            {"timeout_ms": timeout_ms} if timeout_ms else {}))
    if kind == "mysql":
        # Connects, then refuses a user that can write, directly or through
        # any of its roles (unless the person's own config allows it).
        from truequery.adapters.mysql import open_connection as open_mysql
        return open_mysql(name, spec, **(
            {"timeout_ms": timeout_ms} if timeout_ms else {}))
    if kind not in LOCAL_KINDS:
        raise AdapterError(
            f"this version of TrueQuery can't open {kind} connections yet")
    path = resolve_local_path(project_root, spec["path"])
    if kind == "sqlite":
        from truequery.adapters.sqlite import SQLiteAdapter
        adapter = SQLiteAdapter(path, connection_name=name)
    else:
        from truequery.adapters.duckdb import DuckDBAdapter
        adapter = DuckDBAdapter(path, connection_name=name)
    # DATA.md's `allow_write_role: true` on a local file: a notice that it
    # changes nothing. The CLI shows notices (stderr, the receipt's
    # Warning, evidence); the hooks never read them, so they are unchanged.
    adapter.notices = tuple(spec.get("notices") or ())
    return adapter
