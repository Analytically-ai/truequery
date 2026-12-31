"""Postgres, read-only three times over:

1. **The role.** On every connect, `check_role_readonly` asks Postgres what
   the role can do (`has_table_privilege`, which sees grants through role
   membership and `pg_write_all_data`; schema and database CREATE;
   superuser; BYPASSRLS). A role that can write is refused unless the
   person's own config allows it for this project and connection
   (`allow_write_role` in ~/.config/truequery/config.yaml; DATA.md can't).
2. **The session.** `default_transaction_read_only=on`, `read_only = True`,
   no autocommit, a statement and lock timeout, and a rollback after every
   query.
3. **The query.** `sql_gate.check_readonly` lets only one SELECT through,
   before anything reaches the server.

Errors are `errors.scrub`bed (the SQLSTATE stays; values go); when the
server's `lc_messages` isn't English, only the class and SQLSTATE. The driver,
`psycopg` 3, is imported only here, and only when a connection is opened.
"""

from __future__ import annotations

import contextlib
import hashlib
import time

from truequery.adapters import errors
from truequery.adapters.base import (
    ColumnMeta, DryRunEstimate, QueryResult, RoleCheckResult, TableMeta)
from truequery.adapters.sql_gate import check_readonly
from truequery.adapters.sqlite import check_limits

INSTALL_HINT = ('Postgres needs the driver. Run: pip install "truequery[postgres]"')
DEFAULT_TIMEOUT_MS = 15_000
LOCK_TIMEOUT_MS = 2_000
CONNECT_TIMEOUT_S = 10
WRITE_ROLE_NOTE = ("connected as a role that can write; reads only, in a "
                   "read-only transaction")

# No `%` here: these run with parameters too (psycopg placeholders).
# Postgres's predefined roles that reach the server itself, and what a
# member can do there.
SERVER_ROLES = {"pg_read_server_files": "read files",
                "pg_write_server_files": "write files",
                "pg_execute_server_program": "run programs",
                "pg_signal_backend": "cancel and end other sessions"}
# A role that can't write tables but can reach the server or make roles.
MORE_THAN_READ = "the role can do more than read"
_NOT_SYSTEM = ("n.nspname NOT IN ('pg_catalog', 'information_schema') "
               "AND n.nspname !~ '^pg_(toast|temp_)'")

_INTEGER = {"smallint", "integer", "bigint", "smallserial", "serial",
            "bigserial", "int2", "int4", "int8"}
_NUMBER = ("numeric", "decimal", "real", "double precision", "float4",
           "float8", "money")


# Shared with the MySQL adapter: callers catch them from `errors`.
DriverMissing = errors.DriverMissing   # psycopg isn't installed
RoleRefused = errors.RoleRefused       # the role can write; not allowed


def _import_psycopg():
    try:
        import psycopg
    except ImportError:
        raise DriverMissing(INSTALL_HINT) from None
    return psycopg


def logical_type(native: str) -> str:
    t = (native or "").lower()
    if t.startswith("timestamp"):
        return "timestamp"
    if t == "date":
        return "date"
    if t in ("boolean", "bool"):
        return "boolean"
    if t in _INTEGER:
        return "integer"
    if t.startswith(_NUMBER):
        return "number"
    return "string"


def time_zone(native: str) -> str | None:
    return "UTC" if (native or "").lower().startswith(
        "timestamp with time zone") else None


def session_options(timeout_ms: int) -> str:
    ms = int(timeout_ms)
    return (f"-c default_transaction_read_only=on "
            f"-c statement_timeout={ms} "
            f"-c lock_timeout={LOCK_TIMEOUT_MS} "
            f"-c idle_in_transaction_session_timeout={max(ms, 1000) * 2}")


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def fix_sql(database: str, schemas: list[str]) -> tuple[str, ...]:
    """The statements that make a read-only role for TrueQuery."""
    lines = ["CREATE ROLE truequery_ro LOGIN PASSWORD '…';",
             f"GRANT CONNECT ON DATABASE {_quote_ident(database)} TO truequery_ro;"]
    for sch in (schemas or ["<schema>"]):
        q = sch if sch == "<schema>" else _quote_ident(sch)
        lines += [
            f"GRANT USAGE ON SCHEMA {q} TO truequery_ro;",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {q} TO truequery_ro;",
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA {q} GRANT SELECT ON TABLES "
            "TO truequery_ro;",
        ]
    return tuple(lines)


def _tables(count: int) -> str:
    return f"{count:,} table{'s' if count != 1 else ''}"


class PostgresAdapter:
    dialect = "postgres"

    def __init__(self, conninfo: str = "", *, connection_name: str,
                 params: dict | None = None,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS) -> None:
        check_limits(1, timeout_ms)
        psycopg = _import_psycopg()
        self.connection_name = connection_name
        self.allow_write_role = False
        self.role: RoleCheckResult | None = None
        self._timeout_ms = int(timeout_ms)
        self._in_txn = False
        # Until the server says its messages are in English, errors show
        # their code only (`errors.english_messages`).
        self.english_messages = False
        kwargs = dict(params or {})
        kwargs.update(options=session_options(timeout_ms),
                      application_name="truequery",
                      autocommit=False)
        kwargs.setdefault("connect_timeout", CONNECT_TIMEOUT_S)
        try:
            self._con = psycopg.connect(conninfo, **kwargs)
            self._con.read_only = True
        except Exception as exc:  # noqa: BLE001 - driver errors are scrubbed
            raise errors.AdapterError(
                "can't connect: " + errors.scrub(exc, connecting=True)) from None
        try:
            lc = self._catalog("SHOW lc_messages")[0][0]
        except Exception:  # noqa: BLE001 - then only codes are shown
            lc = None
        self.english_messages = errors.english_messages(lc)

    @property
    def role_words(self) -> str:
        """What an allowed role can do, for the warning every run prints:
        "can write", or "can do more than read" (it can't write tables but
        reaches the server or makes roles)."""
        if self.role is not None and self.role.how == MORE_THAN_READ:
            return "can do more than read"
        return "can write"

    # -- plumbing -----------------------------------------------------------

    def _conn(self):
        if self._con is None:
            raise errors.AdapterError("the connection is closed")
        return self._con

    def _catalog(self, sql: str, params: tuple = ()) -> list[tuple]:
        """Our own catalog queries (fixed text, values as parameters), in a
        read-only transaction that is always rolled back."""
        con = self._conn()
        try:
            with con.cursor() as cur:
                self._savepoint(cur)
                cur.execute(sql, params or None)
                rows = cur.fetchall()
                self._release(cur)
                return rows
        except Exception as exc:  # noqa: BLE001
            self._undo_savepoint()
            raise errors.QueryFailed(
                errors.scrub(exc, english=self.english_messages),
                code=errors.error_code(exc)) from None
        finally:
            self._end()

    # Inside `transaction()`, each query runs under a savepoint: a failing
    # one is undone alone and the transaction (and its snapshot) goes on.
    # Outside it, every query is its own transaction, rolled back.
    def _savepoint(self, cur) -> None:
        if self._in_txn:
            cur.execute("SAVEPOINT truequery_q")

    def _release(self, cur) -> None:
        if self._in_txn:
            cur.execute("RELEASE SAVEPOINT truequery_q")

    def _undo_savepoint(self) -> None:
        if self._in_txn and self._con is not None:
            try:
                self._con.execute("ROLLBACK TO SAVEPOINT truequery_q")
            except Exception:  # noqa: BLE001 - then _end's rollback ends it
                self._in_txn = False
                self._rollback()

    def _end(self) -> None:
        if not self._in_txn:
            self._rollback()

    @contextlib.contextmanager
    def transaction(self):
        """One read-only, repeatable-read transaction for a query and the
        result checks' own queries (`verify --query`): they all see the same
        snapshot, so the fan-out count describes the rows the query read.
        Always rolled back at the end."""
        con = self._conn()
        psycopg = _import_psycopg()
        self._rollback()
        old = con.isolation_level
        con.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        self._in_txn = True
        try:
            yield self
        finally:
            self._in_txn = False
            self._rollback()
            try:
                con.isolation_level = old
            except Exception:  # noqa: BLE001 - a closed connection
                pass

    def _rollback(self) -> None:
        try:
            if self._con is not None:
                self._con.rollback()
        except Exception:  # noqa: BLE001 - a broken connection: nothing to undo
            pass

    # -- the interface ------------------------------------------------------

    def check_role_readonly(self) -> RoleCheckResult:
        """What this role can change, as Postgres itself answers it."""
        (sup, bypass, createrole, createdb, replication, db, can_create_db,
         wad_exists, in_wad, *in_server) = self._catalog(
            "SELECT r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb, "
            "r.rolreplication, current_database(), "
            "has_database_privilege(current_user, current_database(), 'CREATE'), "
            "EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pg_write_all_data'), "
            # USAGE: the role's rights apply now; MEMBER: also through a
            # SET ROLE (NOINHERIT), which is enough to reach the server.
            + ", ".join(
                f"COALESCE((SELECT pg_has_role(current_user, w.oid, '{how}') "
                f"  FROM pg_roles w WHERE w.rolname = '{name}'), false)"
                for name, how in (("pg_write_all_data", "USAGE"),
                                  *((n, "MEMBER") for n in SERVER_ROLES))) +
            " FROM pg_roles r WHERE r.rolname = current_user")[0]
        problems: list[str] = []
        if sup:
            problems.append("it is a superuser, so it can change anything in "
                            "the database")
        else:
            # Per writable table: does the privilege come from the role
            # itself (owner or a direct grant), from PUBLIC, or only from a
            # role it belongs to (including pg_write_all_data)?
            rows = self._catalog(
                "SELECT "
                "  c.relowner = u.oid "
                "  OR EXISTS (SELECT 1 FROM aclexplode(COALESCE(c.relacl, "
                "     acldefault('r', c.relowner))) a WHERE a.grantee = u.oid "
                "     AND a.privilege_type IN ('INSERT','UPDATE','DELETE','TRUNCATE')), "
                "  EXISTS (SELECT 1 FROM aclexplode(COALESCE(c.relacl, "
                "     acldefault('r', c.relowner))) a WHERE a.grantee = 0 "
                "     AND a.privilege_type IN ('INSERT','UPDATE','DELETE','TRUNCATE')) "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "CROSS JOIN (SELECT oid FROM pg_roles WHERE rolname = current_user) u "
                "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND " + _NOT_SYSTEM +
                " AND has_table_privilege(current_user, c.oid, "
                "'INSERT,UPDATE,DELETE,TRUNCATE')")
            direct = sum(1 for d, _p in rows if d)
            public = sum(1 for d, p in rows if not d and p)
            member = len(rows) - direct - public
            if direct:
                problems.append(f"it can change {_tables(direct)} it owns or "
                                "was granted directly")
            if public:
                problems.append(f"it can change {_tables(public)} that "
                                "everyone (PUBLIC) may change")
            if member and wad_exists and in_wad:
                problems.append(f"it can change {_tables(member)} through "
                                "pg_write_all_data (it can write to every table)")
            elif member:
                problems.append(f"it can change {_tables(member)} through its "
                                "membership in another role")
            elif in_wad:
                problems.append("it is a member of pg_write_all_data, so it "
                                "can write to every table")
            (n_create,) = self._catalog(
                "SELECT count(*) FROM pg_namespace n WHERE " + _NOT_SYSTEM +
                " AND has_schema_privilege(current_user, n.oid, 'CREATE')")[0]
            if n_create:
                problems.append(
                    f"it can create tables in {n_create:,} "
                    f"schema{'s' if n_create != 1 else ''}")
            if can_create_db:
                problems.append("it can create schemas in the database")
        writes = bool(problems)
        if not sup:
            if createrole:
                problems.append("it can create and change roles (CREATEROLE)")
            if createdb:
                problems.append("it can create databases (CREATEDB)")
            if replication:
                problems.append("it can start replication and change "
                                "replication slots (REPLICATION)")
            for name, member in zip(SERVER_ROLES, in_server):
                if member:
                    problems.append(f"it is a member of {name}, so it can "
                                    f"{SERVER_ROLES[name]} on the database server")
        if bypass:
            problems.append("it can bypass row-level security (BYPASSRLS)")
        if not problems:
            return RoleCheckResult(
                read_only=True,
                how="the role has no write, create or bypass privileges, "
                    "can't create roles or databases, can't replicate and "
                    "can't reach the server's files, programs or other "
                    "sessions (asked Postgres: has_table_privilege, "
                    "has_schema_privilege, has_database_privilege, pg_has_role)")
        schemas = [r[0] for r in self._catalog(
            "SELECT DISTINCT n.nspname FROM pg_class c JOIN pg_namespace n "
            "ON n.oid = c.relnamespace WHERE c.relkind IN ('r','p','v','m','f') "
            "AND " + _NOT_SYSTEM + " ORDER BY 1 LIMIT 5")]
        return RoleCheckResult(read_only=False,
                               how=("the role can write" if writes or bypass else
                                    MORE_THAN_READ),
                               problems=tuple(problems),
                               fix_sql=fix_sql(db, schemas))

    def dry_run(self, sql: str) -> DryRunEstimate:
        return DryRunEstimate(supported=False)

    def execute_readonly(self, sql: str, *, max_rows: int = 10_000,
                         timeout_ms: int = DEFAULT_TIMEOUT_MS,
                         max_bytes: int | None = None) -> QueryResult:
        check_limits(max_rows, timeout_ms)
        gate = check_readonly(sql, self.dialect)
        if not gate.ok:
            raise errors.QueryRefused(gate.reason)
        con = self._conn()
        start = time.monotonic()
        try:
            with con.cursor() as cur:
                self._savepoint(cur)
                cur.execute("SELECT set_config('statement_timeout', %s, true)",
                            (str(int(timeout_ms)),))
                # No parameters: psycopg sends the text as it is.
                cur.execute(sql)
                columns = tuple(d.name for d in (cur.description or ()))
                fetched = cur.fetchmany(max_rows + 1)
                self._release(cur)
        except Exception as exc:  # noqa: BLE001 - every driver error is scrubbed
            self._undo_savepoint()
            code = errors.error_code(exc)
            if code == "57014":
                raise errors.QueryTimeout(
                    f"the query ran longer than {timeout_ms} ms and was "
                    "stopped", code=code) from None
            raise errors.QueryFailed(
                errors.scrub(exc, sql=sql, english=self.english_messages),
                code=code) from None
        finally:
            self._end()
        truncated = len(fetched) > max_rows
        rows = tuple(tuple(r) for r in fetched[:max_rows])
        return QueryResult(
            columns=columns, rows=rows, row_count=len(rows),
            truncated=truncated, bytes_scanned=None,
            duration_ms=int(round((time.monotonic() - start) * 1000)),
            query_sha256=hashlib.sha256(sql.encode("utf-8")).hexdigest())

    def resolve_relation(self, name: str) -> str | None:
        """`schema.table` for a table name as a query writes it (`orders`,
        `shop.orders`, `"Orders"`), resolved the way Postgres resolves it:
        a bare name through the role's `search_path`. None when the role
        sees no such table. Catalog only."""
        rows = self._catalog(
            "SELECT n.nspname, c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.oid = to_regclass(%s::text)", (name,))
        return f"{rows[0][0]}.{rows[0][1]}" if rows else None

    def introspect_schema(self, *, schema: str | None = None,
                          tables: list[str] | None = None) -> list[TableMeta]:
        """Tables and views from the catalog (`pg_catalog`), with the row
        estimate Postgres keeps (`reltuples`): never a table scan."""
        cols = self._catalog(
            "SELECT n.nspname, c.relname, a.attname, "
            "format_type(a.atttypid, a.atttypmod), a.attnotnull, c.reltuples "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = c.oid "
            "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND a.attnum > 0 "
            "AND NOT a.attisdropped AND " + _NOT_SYSTEM +
            " AND (%s::text IS NULL OR n.nspname = %s::text) "
            "AND has_table_privilege(current_user, c.oid, 'SELECT') "
            "ORDER BY n.nspname, c.relname, a.attnum", (schema, schema))
        keys = self._catalog(
            "SELECT n.nspname, c.relname, k.conname, k.contype, a.attname "
            "FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL unnest(k.conkey) WITH ORDINALITY AS u(attnum, ord) "
            "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = u.attnum "
            "WHERE k.contype IN ('p', 'u') AND " + _NOT_SYSTEM +
            " AND (%s::text IS NULL OR n.nspname = %s::text) "
            "ORDER BY n.nspname, c.relname, k.conname, u.ord", (schema, schema))
        wanted = None if tables is None else {str(t).lower() for t in tables}

        def keep(sch: str, tbl: str) -> bool:
            return wanted is None or tbl.lower() in wanted or \
                f"{sch}.{tbl}".lower() in wanted

        by_table: dict[tuple[str, str], list[ColumnMeta]] = {}
        approx: dict[tuple[str, str], int | None] = {}
        for sch, tbl, col, native, notnull, reltuples in cols:
            if not keep(sch, tbl):
                continue
            by_table.setdefault((sch, tbl), []).append(ColumnMeta(
                name=col, native_type=str(native),
                logical_type=logical_type(str(native)),
                nullable=not notnull, time_zone=time_zone(str(native))))
            # -1 (never analysed) or a view: no estimate.
            approx[(sch, tbl)] = (int(reltuples) if reltuples is not None
                                  and reltuples >= 0 else None)
        constraints: dict[tuple[str, str], dict[tuple[str, str], list[str]]] = {}
        for sch, tbl, cname, ctype, col in keys:
            constraints.setdefault((sch, tbl), {}).setdefault(
                (str(ctype), cname), []).append(col)
        out = []
        for (sch, tbl), columns in by_table.items():
            pk: tuple[str, ...] = ()
            uniques: list[tuple[str, ...]] = []
            for (ctype, _cname), kcols in sorted(constraints.get((sch, tbl), {}).items()):
                if ctype == "p":
                    pk = tuple(kcols)
                elif tuple(kcols) not in uniques:
                    uniques.append(tuple(kcols))
            out.append(TableMeta(
                relation=f"{sch}.{tbl}", columns=tuple(columns),
                primary_key=pk, unique_keys=tuple(sorted(uniques)),
                approx_rows=approx.get((sch, tbl))))
        return out

    def close(self) -> None:
        if self._con is not None:
            try:
                self._rollback()
                self._con.close()
            finally:
                self._con = None


# True while `truequery mcp` runs a tool: a connection string comes only
# from the server's own environment (`dsn_env`), never from a dbt profile
# file outside the project.
DSN_ENV_ONLY = False


def dsn_for(spec: dict, environ: dict | None = None) -> tuple[str, dict]:
    """(conninfo, params) for a validated postgres connection: the
    connection string from `dsn_env`, or libpq parameters from a dbt
    profile. Never returns or prints the value in an error."""
    import os
    env = os.environ if environ is None else environ
    if DSN_ENV_ONLY and not spec.get("dsn_env"):
        raise errors.AdapterError(
            "the MCP tools read a connection string only from an environment "
            "variable in the MCP server's environment (`dsn_env`), not from a "
            "dbt profile: add `dsn_env` to the connection in DATA.md and set "
            "the variable in the client's MCP config (`env`)")
    if spec.get("dsn_env"):
        name = spec["dsn_env"]
        value = env.get(name)
        if not value:
            raise errors.AdapterError(
                f"the environment variable {name} isn't set (it should hold "
                "the connection string, such as "
                "postgresql://truequery_ro@host/db; the password can go in "
                "PGPASSWORD or ~/.pgpass)")
        return value, {}
    prof = spec.get("dbt_profile") or {}
    from truequery.adapters.dbt_profiles import load_profile
    return "", load_profile(str(prof.get("profile")), prof.get("target"),
                            environ=env)


def refusal_text(name: str, role: RoleCheckResult, spec: dict) -> str:
    """What `truequery` prints when the role can write (exit 2)."""
    where = (f"the environment variable {spec['dsn_env']}"
             if spec.get("dsn_env") else "your dbt profile")
    what = (MORE_THAN_READ if role.how == MORE_THAN_READ else "the role can write")
    lines = [f"connection {name}: {what}, so TrueQuery won't use it. What it "
             "can do:"]
    lines += [f"  - {p}" for p in role.problems]
    lines.append("To fix it, connect as a read-only role. As an administrator, "
                 "run:")
    lines += [f"  {s}" for s in role.fix_sql]
    lines.append(f"Then put that role's connection string in {where}.")
    from truequery.adapters import write_role_fix
    lines.append(write_role_fix(name, spec))
    return "\n".join(lines)


def open_connection(name: str, spec: dict, *,
                    timeout_ms: int = DEFAULT_TIMEOUT_MS,
                    environ: dict | None = None) -> PostgresAdapter:
    """Connect, run the role check, and refuse a role that can write unless
    `spec["allow_write_role"]` is true (then `adapter.allow_write_role` is
    True and every caller must say so). `adapters.connect` sets it from the
    person's own config only (`adapters.write_role_spec`), never DATA.md."""
    conninfo, params = dsn_for(spec, environ)
    adapter = PostgresAdapter(conninfo, connection_name=name, params=params,
                              timeout_ms=timeout_ms)
    try:
        role = adapter.check_role_readonly()
    except Exception:
        adapter.close()
        raise
    adapter.role = role
    if not role.read_only:
        if not spec.get("allow_write_role"):
            adapter.close()
            raise RoleRefused(refusal_text(name, role, spec), role=role)
        adapter.allow_write_role = True
    return adapter
