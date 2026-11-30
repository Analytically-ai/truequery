"""The read-only gate: only one statement that reads gets through.

`check_readonly(sql, dialect)` parses the query with sqlglot in the target
dialect. It allows exactly one statement whose root is a SELECT, a set
operation (UNION, INTERSECT, EXCEPT) or a WITH around them, and it refuses
anything in the tree that changes data, the session or the engine. A short
list of side-effecting and file-reading functions is refused as a second
line of defence; the allowlist is the first.

This gate is not the guarantee: every adapter also opens its database
read-only (a read-only file, a read-only transaction, a read-only role).
The reason it gives names the statement type or the function, never the
query text.
"""

from __future__ import annotations

import contextlib
import logging
import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError


@dataclass(frozen=True)
class GateResult:
    ok: bool
    reason: str


_ALLOWED = ("only one read-only SELECT can run (UNION, INTERSECT, EXCEPT "
            "and WITH are fine)")

# Nodes refused anywhere in the tree, with the words the reason uses.
_REFUSED_NODES: tuple[tuple[type[exp.Expression], str], ...] = (
    (exp.Insert, "INSERT"),
    (exp.Update, "UPDATE"),
    (exp.Delete, "DELETE"),
    (exp.Merge, "MERGE"),
    (exp.Create, "CREATE"),
    (exp.Drop, "DROP"),
    (exp.Alter, "ALTER"),
    (exp.TruncateTable, "TRUNCATE"),
    (exp.Copy, "COPY"),
    (exp.Grant, "GRANT"),
    (exp.Revoke, "REVOKE"),
    (exp.Transaction, "a transaction command"),
    (exp.Commit, "COMMIT"),
    (exp.Rollback, "ROLLBACK"),
    (exp.Set, "SET"),
    (exp.Pragma, "PRAGMA"),
    (exp.Attach, "ATTACH"),
    (exp.Detach, "DETACH"),
    (exp.Install, "INSTALL"),
    (exp.Use, "USE"),
    (exp.Into, "SELECT … INTO"),
    (exp.Lock, "FOR UPDATE / FOR SHARE"),
    (exp.Analyze, "ANALYZE"),
    (exp.LoadData, "LOAD"),
    (exp.Export, "EXPORT"),
    (exp.Kill, "KILL"),
    (exp.Cache, "CACHE"),
    (exp.Uncache, "UNCACHE"),
    (exp.Refresh, "REFRESH"),
    (exp.Comment, "COMMENT"),
    (exp.Declare, "DECLARE"),
    (exp.Execute, "EXECUTE"),
)

# Root statements that read but aren't on the allowlist, named in the reason.
_ROOT_NAMES = {
    exp.Values: "VALUES",
    exp.Describe: "DESCRIBE",
    exp.Show: "SHOW",
    exp.Summarize: "SUMMARIZE",
    exp.Pivot: "PIVOT",
}

# Second line of defence: functions with side effects or that reach outside
# the database. Exact names, plus prefixes (ending in `*`).
_FUNCS_ALL_DIALECTS = (
    # Postgres
    "dblink", "dblink_*", "pg_read_file", "pg_read_binary_file", "pg_ls_dir",
    "lo_*", "pg_terminate_backend", "pg_cancel_backend",
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_notify",
    "pg_advisory_*", "pg_try_advisory_*", "set_config", "nextval", "setval",
    "pg_logical_emit_message", "pg_reload_conf", "pg_switch_wal",
    # run SQL given as a string, which the gate can't see into
    "query_to_xml*", "query_to_xmlschema", "query", "query_table",
    # read the environment, where connection strings live
    "getenv",
    # SQLite
    "load_extension",
)
_FUNCS_DUCKDB = (
    "read_csv*", "read_json*", "read_ndjson*", "read_parquet", "parquet_*",
    "read_text", "read_blob", "read_xlsx", "glob", "sniff_csv",
    "sqlite_scan", "sqlite_attach", "postgres_scan*", "postgres_attach",
)

# A quoted table name that looks like a file: DuckDB reads such names as
# files ("replacement scans").
_FILE_LIKE_NAME = re.compile(
    r"[/\\:*?]|\.(?:csv|tsv|txt|json|jsonl|ndjson|parquet|xlsx|gz|zst|arrow)$",
    re.IGNORECASE)

_DIALECT_ALIASES = {"postgresql": "postgres", "pg": "postgres"}


def _refused(reason: str) -> GateResult:
    return GateResult(False, reason)


@contextlib.contextmanager
def _quiet_sqlglot():
    """sqlglot warns on stderr for every statement it reads only as a
    Command; the gate's answer is the only output."""
    logger = logging.getLogger("sqlglot")
    before = logger.level
    if logger.getEffectiveLevel() < logging.ERROR:
        logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(before)


def _func_names(node: exp.Func) -> set[str]:
    if isinstance(node, exp.Anonymous):
        return {str(node.name).lower()}
    names = {node.sql_name().lower()}
    with contextlib.suppress(Exception):
        names.update(str(n).lower() for n in type(node).sql_names())
    return names


def _matches(name: str, patterns: tuple[str, ...]) -> str | None:
    for pat in patterns:
        if pat.endswith("*"):
            if name.startswith(pat[:-1]):
                return pat
        elif name == pat:
            return pat
    return None


def _command_word(node: exp.Command) -> str:
    word = str(node.this or "").strip().split(" ")[0]
    if re.fullmatch(r"[A-Za-z]{1,20}", word):
        word = word.upper()
        if word == "EXPLAIN":
            expr = node.expression
            rest = str(expr.name if isinstance(expr, exp.Expression) else expr or "")
            rest = rest.lstrip().upper()
            if rest.startswith("ANALYZE") or rest.startswith("(ANALYZE"):
                return "EXPLAIN ANALYZE (it runs the query)"
        return word
    return "a command"


def _string_literal_table(table: exp.Table, sql: str) -> bool:
    """True when the table is written as a string literal (`FROM 'x.csv'`)
    or as a quoted name that looks like a file."""
    ident = table.this
    if not isinstance(ident, exp.Identifier) or not ident.quoted:
        return False
    start = ident.meta.get("start") if ident.meta else None
    if isinstance(start, int) and 0 <= start < len(sql) and sql[start] == "'":
        return True
    return bool(_FILE_LIKE_NAME.search(str(ident.this)))


def check_readonly(sql: str, dialect: str) -> GateResult:
    """Let one read-only statement through; refuse everything else."""
    if not isinstance(sql, str) or not sql.strip():
        return _refused("there is no query to run")
    d = _DIALECT_ALIASES.get(str(dialect or "").lower(), str(dialect or "").lower())
    try:
        sqlglot.Dialect.get_or_raise(d)
    except (ValueError, SqlglotError):
        return _refused("unknown SQL dialect")
    try:
        with _quiet_sqlglot():
            statements = [s for s in sqlglot.parse(sql, read=d)
                          if s is not None and not isinstance(s, exp.Semicolon)]
    except (SqlglotError, RecursionError, ValueError):
        return _refused(f"the query couldn't be parsed as {d} SQL")
    if not statements:
        return _refused("there is no query to run")
    if len(statements) > 1:
        return _refused(f"{len(statements)} statements found: {_ALLOWED}")
    root = statements[0]
    while isinstance(root, (exp.Subquery, exp.Paren)) and not root.alias:
        root = root.this

    # Refused nodes first, so a data-modifying CTE names what it does.
    for node in root.walk():
        if isinstance(node, exp.Command):
            return _refused(f"{_command_word(node)} isn't allowed: {_ALLOWED}")
        for cls, words in _REFUSED_NODES:
            if isinstance(node, cls):
                return _refused(f"{words} isn't allowed: {_ALLOWED}")

    if not isinstance(root, (exp.Select, exp.SetOperation)):
        name = next((v for k, v in _ROOT_NAMES.items() if isinstance(root, k)),
                    None)
        if name is None:
            return _refused(f"this statement isn't a SELECT: {_ALLOWED}")
        return _refused(f"{name} isn't allowed: {_ALLOWED}")

    for node in root.walk():
        if isinstance(node, exp.Func):
            names = _func_names(node)
            for name in sorted(names):
                hit = _matches(name, _FUNCS_ALL_DIALECTS)
                if hit is None and d == "duckdb":
                    hit = _matches(name, _FUNCS_DUCKDB)
                if hit is not None:  # `name` matched the list: a function name, not data
                    return _refused(
                        f"the function {name} isn't allowed (it has side "
                        "effects or reads outside the database)")
        if d == "duckdb" and isinstance(node, exp.Table) and _string_literal_table(node, sql):
            return _refused(
                "a file named as a table isn't allowed (DuckDB would read "
                "the file); query a table in the database")
    return GateResult(True, "one read-only SELECT")
