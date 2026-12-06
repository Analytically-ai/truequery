"""The database adapter interface (0.3, plan §2.1). Frozen: the Postgres
adapter, the result checks and the join PR all code against this file, so a
field changes here only with a note in the PR that changes it.

No driver is imported here. Every adapter opens its database read-only and
runs a query only after `sql_gate.check_readonly` has let it through.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class RoleCheckResult:
    """Whether the connection can change anything, and how we know."""
    read_only: bool
    how: str                         # e.g. "role has no write privileges"
    problems: tuple[str, ...] = ()   # plain words, never names of data
    fix_sql: tuple[str, ...] = ()    # statements that make a read-only role


@dataclass(frozen=True)
class DryRunEstimate:
    supported: bool
    bytes_scanned: int | None = None
    plan_summary: str | None = None
    blocked_reason: str | None = None  # set when bytes_scanned > max_bytes_scanned


@dataclass(frozen=True)
class QueryResult:
    columns: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]   # truncated to max_rows
    row_count: int                      # exact count if <= max_rows, else truncated=True
    truncated: bool
    bytes_scanned: int | None
    duration_ms: int
    query_sha256: str


@dataclass(frozen=True)
class ColumnMeta:
    name: str
    native_type: str
    logical_type: str                   # string|integer|number|boolean|date|timestamp
    nullable: bool
    time_zone: str | None               # "UTC" for TIMESTAMPTZ, None for naive TIMESTAMP


@dataclass(frozen=True)
class TableMeta:
    relation: str                       # schema.table
    columns: tuple[ColumnMeta, ...]
    primary_key: tuple[str, ...]
    unique_keys: tuple[tuple[str, ...], ...]
    approx_rows: int | None


class DatabaseAdapter(Protocol):
    dialect: str                        # sqlite | duckdb | postgres | mysql | bigquery | snowflake
    connection_name: str
    def check_role_readonly(self) -> RoleCheckResult: ...
    def dry_run(self, sql: str) -> DryRunEstimate: ...
    def execute_readonly(self, sql: str, *, max_rows: int = 10_000,
                         timeout_ms: int = 15_000,
                         max_bytes: int | None = None) -> QueryResult: ...
    def introspect_schema(self, *, schema: str | None = None,
                          tables: list[str] | None = None) -> list[TableMeta]: ...
    def close(self) -> None: ...
