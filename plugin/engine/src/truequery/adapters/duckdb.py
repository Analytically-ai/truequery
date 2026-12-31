"""DuckDB, read-only by construction: the database file is opened with
`verify`'s opener (`read_only=True`, no file or network access outside it,
configuration locked). Every query passes the gate first."""

from __future__ import annotations

import hashlib
import threading
import time

from truequery import verify
from truequery.adapters import errors
from truequery.adapters.base import (
    ColumnMeta, DryRunEstimate, QueryResult, RoleCheckResult, TableMeta)
from truequery.adapters.sql_gate import check_readonly
from truequery.adapters.sqlite import check_limits

_INTEGER_TYPES = {
    "TINYINT", "SMALLINT", "INTEGER", "INT", "BIGINT", "HUGEINT", "UTINYINT",
    "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT", "INT1", "INT2", "INT4",
    "INT8", "LONG", "SHORT",
}


def _logical_type(native: str) -> str:
    t = (native or "").upper()
    if t.startswith("TIMESTAMP") or t == "DATETIME":
        return "timestamp"
    if t == "DATE":
        return "date"
    if t in ("BOOLEAN", "BOOL"):
        return "boolean"
    if t in _INTEGER_TYPES:
        return "integer"
    if t.startswith(("DECIMAL", "NUMERIC", "DOUBLE", "FLOAT", "REAL")):
        return "number"
    return "string"


def _time_zone(native: str) -> str | None:
    t = (native or "").upper()
    return "UTC" if t in ("TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ") else None


class DuckDBAdapter:
    dialect = "duckdb"

    def __init__(self, path: str, *, connection_name: str) -> None:
        self.connection_name = connection_name
        try:
            self._con = verify.open_duckdb_database(path)
        except (verify.VerificationError, verify.DuckDBMissingError) as exc:
            raise errors.AdapterError(str(exc)) from None
        except Exception as exc:  # noqa: BLE001 - driver errors are scrubbed
            raise errors.AdapterError(errors.scrub(exc)) from None

    def _conn(self):
        if self._con is None:
            raise errors.AdapterError("the connection is closed")
        return self._con

    def check_role_readonly(self) -> RoleCheckResult:
        return RoleCheckResult(
            read_only=True,
            how="the database file is opened read-only (DuckDB read_only, "
                "no file access outside it)")

    def dry_run(self, sql: str) -> DryRunEstimate:
        return DryRunEstimate(supported=False)

    def execute_readonly(self, sql: str, *, max_rows: int = 10_000,
                         timeout_ms: int = 15_000,
                         max_bytes: int | None = None) -> QueryResult:
        check_limits(max_rows, timeout_ms)
        gate = check_readonly(sql, self.dialect)
        if not gate.ok:
            raise errors.QueryRefused(gate.reason)
        con = self._conn()
        lock = threading.Lock()
        state = {"running": True, "timed_out": False}

        def _interrupt() -> None:
            # Only while this query runs: an interrupt after it finished
            # must not reach the next one.
            with lock:
                if state["running"]:
                    state["timed_out"] = True
                    con.interrupt()

        timer = threading.Timer(timeout_ms / 1000.0, _interrupt)
        timer.daemon = True
        start = time.monotonic()
        timer.start()
        try:
            cur = con.execute(sql)
            columns = tuple(d[0] for d in (cur.description or ()))
            fetched = cur.fetchmany(max_rows + 1)
        except Exception as exc:  # noqa: BLE001 - every driver error is scrubbed
            with lock:
                state["running"] = False
            if state["timed_out"]:
                raise errors.QueryTimeout(
                    f"the query ran longer than {timeout_ms} ms and was stopped") from None
            raise errors.QueryFailed(errors.scrub(exc, sql=sql),
                                     code=errors.error_code(exc)) from None
        finally:
            with lock:
                state["running"] = False
            timer.cancel()
        truncated = len(fetched) > max_rows
        rows = tuple(tuple(r) for r in fetched[:max_rows])
        return QueryResult(
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            bytes_scanned=None,
            duration_ms=int(round((time.monotonic() - start) * 1000)),
            query_sha256=hashlib.sha256(sql.encode("utf-8")).hexdigest(),
        )

    def introspect_schema(self, *, schema: str | None = None,
                          tables: list[str] | None = None) -> list[TableMeta]:
        """Tables and views from `information_schema` (and the row estimate
        DuckDB keeps in `duckdb_tables()`): the catalog only, never a table
        scan."""
        con = self._conn()
        wanted = None if tables is None else {str(t).lower() for t in tables}
        try:
            cols = con.execute(
                "SELECT table_schema, table_name, column_name, is_nullable, data_type "
                "FROM information_schema.columns "
                "WHERE table_catalog = current_database() "
                "AND table_schema NOT IN ('information_schema', 'pg_catalog') "
                "ORDER BY table_schema, table_name, ordinal_position").fetchall()
            keys = con.execute(
                "SELECT tc.table_schema, tc.table_name, tc.constraint_name, "
                "tc.constraint_type, k.column_name "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage k "
                "ON k.constraint_name = tc.constraint_name "
                "AND k.table_schema = tc.table_schema AND k.table_name = tc.table_name "
                "AND k.table_catalog = tc.table_catalog "
                "WHERE tc.table_catalog = current_database() "
                "AND tc.constraint_type IN ('PRIMARY KEY', 'UNIQUE') "
                "ORDER BY tc.table_schema, tc.table_name, tc.constraint_name, "
                "k.ordinal_position").fetchall()
            sizes = con.execute(
                "SELECT schema_name, table_name, estimated_size FROM duckdb_tables() "
                "WHERE database_name = current_database()").fetchall()
        except Exception as exc:  # noqa: BLE001
            raise errors.QueryFailed(errors.scrub(exc),
                                     code=errors.error_code(exc)) from None

        by_table: dict[tuple[str, str], list[ColumnMeta]] = {}
        for sch, tbl, col, is_nullable, native in cols:
            if schema is not None and sch.lower() != schema.lower():
                continue
            if wanted is not None and tbl.lower() not in wanted and \
                    f"{sch}.{tbl}".lower() not in wanted:
                continue
            by_table.setdefault((sch, tbl), []).append(ColumnMeta(
                name=col, native_type=str(native),
                logical_type=_logical_type(str(native)),
                nullable=str(is_nullable).upper() != "NO",
                time_zone=_time_zone(str(native))))
        constraints: dict[tuple[str, str], dict[tuple[str, str], list[str]]] = {}
        for sch, tbl, cname, ctype, col in keys:
            constraints.setdefault((sch, tbl), {}).setdefault((ctype, cname), []).append(col)
        approx = {(s, t): (int(n) if n is not None else None) for s, t, n in sizes}

        out = []
        for (sch, tbl), columns in by_table.items():
            pk: tuple[str, ...] = ()
            uniques = []
            for (ctype, _cname), kcols in sorted(constraints.get((sch, tbl), {}).items()):
                if ctype == "PRIMARY KEY":
                    pk = tuple(kcols)
                elif tuple(kcols) not in uniques:
                    uniques.append(tuple(kcols))
            if pk:
                pk_set = set(pk)
                columns = [c if c.name not in pk_set else ColumnMeta(
                    c.name, c.native_type, c.logical_type, False, c.time_zone)
                    for c in columns]
            out.append(TableMeta(
                relation=f"{sch}.{tbl}", columns=tuple(columns), primary_key=pk,
                unique_keys=tuple(sorted(uniques)), approx_rows=approx.get((sch, tbl))))
        return out

    def close(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            finally:
                self._con = None
