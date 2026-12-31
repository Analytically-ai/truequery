"""SQLite, read-only by construction: the file is opened with `verify`'s
opener (`mode=ro`, `immutable=1` when nobody has it open, `query_only`), so
nothing a query does can change it. Every query passes the gate first."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time

from truequery import verify
from truequery.resultcheck import MAX_TIMEOUT_MS
from truequery.adapters import errors
from truequery.adapters.base import (
    ColumnMeta, DryRunEstimate, QueryResult, RoleCheckResult, TableMeta)
from truequery.adapters.catalog import CatalogDetails, ForeignKey
from truequery.adapters.sql_gate import check_readonly

# The progress handler runs every this many SQLite VM steps.
_PROGRESS_STEPS = 1000


def _logical_type(native: str) -> str:
    """SQLite's type affinity rules, mapped to the contract's logical types."""
    t = (native or "").upper()
    if "BOOL" in t:
        return "boolean"
    if "DATETIME" in t or "TIMESTAMP" in t:
        return "timestamp"
    if t == "DATE" or t.startswith("DATE "):
        return "date"
    if "INT" in t:
        return "integer"
    if any(k in t for k in ("CHAR", "CLOB", "TEXT")):
        return "string"
    if any(k in t for k in ("REAL", "FLOA", "DOUB", "NUMERIC", "DECIMAL")):
        return "number"
    return "string"


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def check_limits(max_rows: int, timeout_ms: int) -> None:
    if not isinstance(max_rows, int) or max_rows < 1:
        raise ValueError("max_rows must be a positive whole number")
    if not isinstance(timeout_ms, int) or timeout_ms < 1:
        raise ValueError("timeout_ms must be a positive whole number")
    if timeout_ms > MAX_TIMEOUT_MS:
        raise ValueError(f"timeout_ms is at most {MAX_TIMEOUT_MS} (5 minutes)")


class SQLiteAdapter:
    dialect = "sqlite"

    def __init__(self, path: str, *, connection_name: str) -> None:
        self.connection_name = connection_name
        try:
            self._con: sqlite3.Connection | None = verify.open_sqlite_readonly(path)
        except verify.VerificationError as exc:
            raise errors.AdapterError(str(exc)) from None
        except sqlite3.Error as exc:
            raise errors.AdapterError(errors.scrub(exc)) from None

    def _conn(self) -> sqlite3.Connection:
        if self._con is None:
            raise errors.AdapterError("the connection is closed")
        return self._con

    def check_role_readonly(self) -> RoleCheckResult:
        return RoleCheckResult(
            read_only=True,
            how="the database file is opened read-only (SQLite mode=ro, query_only)")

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
        start = time.monotonic()
        deadline = start + timeout_ms / 1000.0
        timed_out = []

        def _stop() -> int:
            if time.monotonic() > deadline:
                timed_out.append(True)
                return 1
            return 0

        con.set_progress_handler(_stop, _PROGRESS_STEPS)
        try:
            cur = con.execute(sql)
            columns = tuple(d[0] for d in (cur.description or ()))
            fetched = cur.fetchmany(max_rows + 1)
            cur.close()
        except Exception as exc:  # noqa: BLE001 - every driver error is scrubbed
            if errors.error_code(exc) == "SQLITE_INTERRUPT" and not timed_out:
                # Only `_stop` ends a query, so it raised: Python handles
                # Ctrl-C there, and SQLite turns it into this error.
                raise KeyboardInterrupt from None
            if timed_out:
                raise errors.QueryTimeout(
                    f"the query ran longer than {timeout_ms} ms and was stopped",
                    code=errors.error_code(exc)) from None
            raise errors.QueryFailed(
                errors.scrub(exc, sql=sql), code=errors.error_code(exc),
                unknown=errors.unknown_name(exc, sql)) from None
        finally:
            con.set_progress_handler(None, 0)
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
        """Tables and views from `sqlite_master` and `PRAGMA table_xinfo`:
        the catalog only, never a table scan. SQLite has one schema per
        file here, `main`."""
        if schema is not None and schema.lower() != "main":
            return []
        wanted = _wanted(tables)
        con = self._conn()
        try:
            listing = con.execute(
                "SELECT name, type, sql FROM sqlite_master "
                "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
                "ORDER BY name").fetchall()
            out = []
            for name, kind, ddl in listing:
                if wanted is not None and name.lower() not in wanted and \
                        f"main.{name}".lower() not in wanted:
                    continue
                out.append(self._table_meta(con, name, kind, ddl or ""))
            return out
        except sqlite3.Error as exc:
            raise errors.QueryFailed(errors.scrub(exc),
                                     code=errors.error_code(exc)) from None

    def catalog_details(self, *, schema: str | None = None) -> CatalogDetails:
        """Views, declared foreign keys and generated columns, from PRAGMAs."""
        con = self._conn()
        try:
            kinds = con.execute("SELECT name, type FROM sqlite_master WHERE "
                                "type IN ('table', 'view') ORDER BY name").fetchall()
            keys, generated = [], set()
            for name, kind in kinds:
                if kind != "table":
                    continue
                generated |= {(f"main.{name}", r[1]) for r in con.execute(
                    f"PRAGMA table_xinfo({_quote_ident(name)})") if r[6] in (2, 3)}
                parts: dict[int, list] = {}
                for row in con.execute("PRAGMA foreign_key_list("
                                       f"{_quote_ident(name)})").fetchall():
                    parts.setdefault(row[0], []).append(row)
                for _id, rows in sorted(parts.items()):
                    rows.sort(key=lambda r: r[1])
                    to = tuple(r[4] for r in rows)
                    keys.append(ForeignKey(
                        f"main.{name}", tuple(r[3] for r in rows),
                        f"main.{rows[0][2]}", () if None in to else to))
        except sqlite3.Error as exc:
            raise errors.QueryFailed(errors.scrub(exc),
                                     code=errors.error_code(exc)) from None
        return CatalogDetails(
            views=frozenset(f"main.{n}" for n, kind in kinds if kind == "view"),
            foreign_keys=tuple(keys), generated=frozenset(generated))

    def _table_meta(self, con, name: str, kind: str, ddl: str) -> TableMeta:
        q = _quote_ident(name)
        # table_info leaves generated columns out (hidden 2 and 3); hidden 1
        # is a virtual table's own, which SELECT * doesn't give either.
        info = [r[:6] for r in con.execute(f"PRAGMA table_xinfo({q})")
                if r[6] != 1]
        pk = tuple(r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5]))
        without_rowid = bool(re.search(r"\bWITHOUT\s+ROWID\b", ddl, re.IGNORECASE))
        rowid_alias = (len(pk) == 1 and kind == "table" and not without_rowid
                       and any(r[1] == pk[0] and str(r[2]).upper() == "INTEGER"
                               for r in info))
        columns = []
        for _cid, col, native, notnull, _dflt, in_pk in info:
            # SQLite lets a PRIMARY KEY column hold NULL unless it is the
            # rowid (INTEGER PRIMARY KEY) or the table is WITHOUT ROWID.
            not_null = bool(notnull) or (bool(in_pk) and (rowid_alias or without_rowid))
            columns.append(ColumnMeta(
                name=col, native_type=str(native or ""),
                logical_type=_logical_type(str(native or "")),
                nullable=not not_null, time_zone=None))
        unique_keys = []
        if kind == "table":
            for _seq, idx, unique, origin, partial in con.execute(
                    f"PRAGMA index_list({q})").fetchall():
                if not unique or partial or origin == "pk":
                    continue
                cols = [r[2] for r in con.execute(
                    f"PRAGMA index_info({_quote_ident(idx)})").fetchall()]
                if cols and all(c is not None for c in cols):
                    key = tuple(cols)
                    if key not in unique_keys:
                        unique_keys.append(key)
        return TableMeta(relation=f"main.{name}", columns=tuple(columns),
                         primary_key=pk, unique_keys=tuple(sorted(unique_keys)),
                         approx_rows=None)

    def close(self) -> None:
        if self._con is not None:
            try:
                self._con.close()
            finally:
                self._con = None


def _wanted(tables: list[str] | None) -> set[str] | None:
    if tables is None:
        return None
    return {str(t).lower() for t in tables}
