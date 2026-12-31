"""The read-only gate: only one statement that reads gets through.

`check_readonly(sql, dialect)` parses the query with sqlglot in the target
dialect. It allows exactly one statement whose root is a SELECT, a set
operation (UNION, INTERSECT, EXCEPT) or a WITH around them, and it refuses
anything in the tree that changes data, the session or the engine. A short
list of side-effecting and file-reading functions is refused as a second
line of defence; the allowlist is the first.

On MySQL every function the query calls must also be one of MySQL's
documented built-ins (`mysql_builtins.py`) or one the owner names in their
own config (`mysql_functions`): any user can call a loadable function an
administrator installed, and native code isn't bound by a read-only
transaction.

This gate is not the guarantee: every adapter also opens its database
read-only (a read-only file, a read-only transaction, a read-only role).
The reason it gives names the statement type or the function, never the
query text.

MySQL runs text sqlglot treats as a comment (`/*! … */` executable
comments, `/*+ … */` hints that can lift the time cap), and its lexer and
sqlglot's disagree on `--` without a space. So for MySQL the gate first
reads the text the way MySQL's lexer does (`mysql_text`): it refuses
executable comments and hints, drops every comment, and spaces out a `--`
that isn't one. The gate checks that text, and the MySQL adapter sends
exactly that text, so the server never sees a comment.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType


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

# PIVOT is refused at any depth (UNPIVOT isn't).
_PIVOT_REFUSED = ("PIVOT isn't supported: write one SUM(CASE WHEN … THEN … "
                  "END) or COUNT(*) FILTER (WHERE …) per value instead")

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
    "dblink*", "lo_*",
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_notify",
    "pg_advisory_*", "pg_try_advisory_*", "set_config", "nextval", "setval",
    # Postgres 16 docs, "Generic File Access Functions"
    "pg_ls_*", "pg_read_file", "pg_read_binary_file", "pg_stat_file",
    # "Server Signaling Functions"
    "pg_cancel_backend", "pg_terminate_backend", "pg_reload_conf",
    "pg_rotate_logfile*", "pg_log_backend_memory_contexts",
    # "Backup Control Functions"
    "pg_create_restore_point", "pg_backup_start", "pg_backup_stop",
    "pg_start_backup", "pg_stop_backup", "pg_switch_wal", "pg_switch_xlog",
    # "Recovery Control Functions"
    "pg_promote", "pg_wal_replay_pause", "pg_wal_replay_resume",
    # "Snapshot Synchronization Functions"
    "pg_export_snapshot", "pg_log_standby_snapshot",
    # "Replication Management Functions"
    "pg_create_physical_replication_slot", "pg_create_logical_replication_slot",
    "pg_drop_replication_slot", "pg_copy_physical_replication_slot",
    "pg_copy_logical_replication_slot", "pg_logical_slot_*",
    "pg_replication_slot_advance", "pg_replication_origin_*",
    "pg_logical_emit_message",
    # "Index Maintenance Functions"
    "brin_summarize_new_values", "brin_summarize_range", "brin_desummarize_range",
    "gin_clean_pending_list",
    # "Statistics Functions" (Monitoring Database Activity): the resets, and
    # the pg_stat_statements extension's
    "pg_stat_reset*", "pg_stat_statements_reset",
    # the adminpack extension: writes and lists the server's files
    "pg_file_*", "pg_logdir_ls",
    # run SQL given as a string, which the gate can't see into
    "query_to_xml*", "query_to_xmlschema", "query", "query_table",
    "ts_stat", "ts_rewrite", "crosstab*", "xpath_table",
    # look up catalog objects by names given as text
    "pg_get_object_address",
    # act outside the read-only transaction: a network call (pgsql-http),
    # another session (pg_background)
    "http", "http_*", "pg_background_*",
    # read the environment, where connection strings live
    "getenv",
    # SQLite
    "load_extension",
)
_FUNCS_DUCKDB = (
    "read_csv*", "read_json*", "read_ndjson*", "read_parquet", "parquet_*",
    "read_text", "read_blob", "read_xlsx", "glob", "sniff_csv",
    "sqlite_scan", "sqlite_attach", "postgres_scan*", "postgres_attach",
    "json_execute_serialized_sql",
)

# A quoted table name that looks like a file: DuckDB reads such names as
# files ("replacement scans").
_FILE_LIKE_NAME = re.compile(
    r"[/\\:*?]|\.(?:csv|tsv|txt|json|jsonl|ndjson|parquet|xlsx|gz|zst|arrow)$",
    re.IGNORECASE)

# MySQL: functions that sleep, burn time, take or wait on locks, read
# server files, set session state, or reach plugins and components that
# change the server.
_FUNCS_MYSQL = (
    "sleep", "benchmark", "get_lock", "release_lock", "release_all_locks",
    "load_file", "last_insert_id", "master_pos_wait", "source_pos_wait",
    "wait_for_executed_gtid_set", "wait_until_sql_thread_after_gtids",
    "service_get_read_locks", "service_get_write_locks",
    "service_release_locks", "version_tokens_*", "keyring_*", "audit_log_*",
    "group_replication_*", "asynchronous_connection_failover_*",
    "mysql_firewall_*", "firewall_*", "set_firewall_mode",
    "set_firewall_group_mode", "gen_dictionary_*", "masking_dictionary_*",
    "audit_api_message_emit_udf", "load_rewrite_rules", "sys_exec",
    "sys_eval",
)
# MySQL keywords that, anywhere outside a string or a quoted name, mean a
# write, a file or a lock (`SELECT … INTO OUTFILE`, `LOCK IN SHARE MODE`).
_MYSQL_WORDS = {
    "INTO": "SELECT … INTO (a file or a variable)",
    "OUTFILE": "INTO OUTFILE", "DUMPFILE": "INTO DUMPFILE",
    "LOCK": "LOCK (LOCK IN SHARE MODE, LOCK TABLES)", "HANDLER": "HANDLER",
}
# Statements sqlglot can't read, named by their first word.
_MYSQL_FIRST_WORDS = ("DO", "HANDLER", "LOAD", "IMPORT", "CLONE", "BINLOG",
                      "XA", "PURGE", "RESET", "RESTART", "SHUTDOWN", "FLUSH",
                      "CHECKSUM", "OPTIMIZE", "REPAIR", "CHECK", "CACHE",
                      "INSTALL", "UNINSTALL", "SIGNAL", "RESIGNAL", "GET",
                      "PREPARE", "DEALLOCATE", "RENAME", "START", "STOP",
                      "CHANGE", "HELP", "TABLE")

_DIALECT_ALIASES = {"postgresql": "postgres", "pg": "postgres"}


def mysql_text(sql: str) -> tuple[str | None, str]:
    """(the text to check and send, "") or (None, why it's refused).

    Reads `sql` as MySQL 8.4's lexer does: '…' and "…" strings with
    backslash escapes and doubled quotes, `…` names with doubled backticks,
    and three comments: `#` and `-- ` (a space or control character after
    the dashes) to the end of the line, and `/* … */`, which doesn't nest.
    `/*!` (MySQL runs what's inside) and `/*+` (optimizer hints, which can
    lift the time cap) are refused; every other comment is dropped; a `--`
    that isn't a comment becomes `- -`, as MySQL reads it. Trailing `;`
    and spaces go. The adapter sets the session's sql_mode so the server
    reads strings the same way (no ANSI_QUOTES, no NO_BACKSLASH_ESCAPES).
    """
    if any(ord(ch) < 32 and ch not in "\t\n\r\f\v" for ch in sql):
        return None, "the query has a control character in it"
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"`":
            j = i + 1
            while j < n:
                if ch != "`" and sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                return None, "the query has a quote that isn't closed"
            out.append(sql[i:j + 1])
            i = j + 1
        elif ch == "#" or (sql.startswith("--", i) and (
                i + 2 >= n or ord(sql[i + 2]) <= 32 or ord(sql[i + 2]) == 127)):
            j = sql.find("\n", i)
            out.append(" ")
            i = n if j < 0 else j
        elif sql.startswith("--", i):
            out.append("- ")
            i += 1
        elif sql.startswith("/*", i):
            if sql.startswith("/*!", i):
                return None, ("an executable comment (/*! … */) isn't "
                              "allowed: MySQL runs what's inside it")
            if sql.startswith("/*+", i):
                return None, ("an optimizer hint (/*+ … */) isn't allowed: "
                              "it can change the time limit")
            j = sql.find("*/", i + 2)
            if j < 0:
                return None, "the query has a comment that isn't closed"
            out.append(" ")
            i = j + 2
        else:
            out.append(ch)
            i += 1
    text = "".join(out).rstrip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    return text, ""


def text_to_run(sql: str, dialect: str) -> str:
    """The text an adapter sends after `check_readonly` let `sql` through:
    for MySQL the comment-free text the gate checked, else `sql` itself."""
    d = _DIALECT_ALIASES.get(str(dialect or "").lower(), str(dialect or "").lower())
    if d == "mysql":
        text, why = mysql_text(sql)
        if text is None:
            raise ValueError(why)
        return text
    return sql


_NOT_WORDS = (TokenType.STRING, TokenType.IDENTIFIER, TokenType.NATIONAL_STRING,
              TokenType.HEX_STRING, TokenType.BIT_STRING, TokenType.BYTE_STRING)


def _mysql_word_refusal(sql: str) -> str | None:
    """MySQL-only refusals on the comment-free text's words (not inside a
    string or a quoted name), before parsing, so the reason names them."""
    try:
        tokens = sqlglot.tokenize(sql, read="mysql")
    except (SqlglotError, ValueError, RecursionError):
        return None  # parsing refuses it next
    words = [str(t.text).upper() for t in tokens if t.token_type not in _NOT_WORDS]
    if words and words[0] in _MYSQL_FIRST_WORDS:
        return f"{words[0]} isn't allowed: {_ALLOWED}"
    if not words or words[0] not in ("SELECT", "WITH", "("):
        return None  # not a SELECT: the tree check names it
    for word in words:
        if word in _MYSQL_WORDS:
            return f"{_MYSQL_WORDS[word]} isn't allowed: {_ALLOWED}"
    return None


def _mysql_tree_refusal(root: exp.Expression) -> str | None:
    """MySQL-only refusals on the parsed tree."""
    for node in root.walk():
        if isinstance(node, exp.PropertyEQ):
            return ("assigning a variable (@x := …) isn't allowed: "
                    f"{_ALLOWED}")
        if isinstance(node, exp.Dot) and isinstance(node.expression, exp.Func):
            return ("a stored function call (schema.function()) isn't "
                    "allowed: it can run anything")
    return None


# -- MySQL: only built-in functions ------------------------------------------
# MySQL lets any user call a loadable function (UDF) an administrator
# installed, without a privilege, and some run shell commands; a stored
# function with SQL SECURITY DEFINER can write. The read-only transaction
# can't stop native code. So on MySQL every function name the query calls
# must be one of MySQL's documented built-ins (mysql_builtins.py), or one
# the owner lists in their own config (`mysql_functions`).

_COMPARE = {TokenType.EQ, TokenType.NEQ, TokenType.LT, TokenType.LTE,
            TokenType.GT, TokenType.GTE, TokenType.NULLSAFE_EQ}
# MySQL's unquoted identifier characters: ASCII letters, digits, $ and _,
# and every character from U+0080 to U+FFFF (a no-break space included);
# its whitespace is ASCII only.
_NAME_CHARS = re.compile("[0-9A-Za-z$_\u0080-\uffff]")
_SPACE = " \t\n\r\f\v"
_STRINGS = {t for t in _NOT_WORDS if t != TokenType.IDENTIFIER}
# What MySQL reads as a number, not a name: 12, 1e5, 0x1F, 0b101. A run
# that starts with digits but isn't one of these (0xevil, 0b1x, 12abc) is
# an identifier to MySQL.
_NUMBER = re.compile(r"[0-9]+(?:[eE][0-9]+)?|0x[0-9A-Fa-f]+|0b[01]+")
_COLUMNS_GROUP = "<json_table columns>"


def _call_name(sql: str, tokens: list, i: int):
    """(name, quoted, spaced, start) of what stands right before the `(`
    at tokens[i], read as MySQL's lexer reads it; None when it's no name
    (an operator, a comma, a string, a number)."""
    pos = tokens[i].start
    j = pos - 1
    while j >= 0 and sql[j] in _SPACE:
        j -= 1
    if j < 0:
        return None
    spaced = j < pos - 1
    prev = tokens[i - 1] if i else None
    if sql[j] == "`":
        if prev is None or prev.token_type != TokenType.IDENTIFIER:
            return None
        return str(prev.text), True, spaced, prev.start
    if not _NAME_CHARS.match(sql[j]):
        return None
    k = j
    while k > 0 and _NAME_CHARS.match(sql[k - 1]):
        k -= 1
    name = sql[k:j + 1]
    if _NUMBER.fullmatch(name):
        return None   # a number, not a name
    return name, False, spaced, k


def _token_before(tokens: list, i: int, start: int):
    k = i - 1
    while k >= 0 and tokens[k].start >= start:
        k -= 1
    return tokens[k] if k >= 0 else None


def _word(token) -> str:
    return str(token.text).upper() if token is not None else ""


def _grammar_context(upper: str, quoted: bool, prev, enclosing, tokens, i,
                     close_of) -> str | None:
    """Why a name followed by `(` isn't a function call in MySQL's grammar,
    or None when it is one. Returns the name of the group it opens."""
    ptype = prev.token_type if prev is not None else None
    if ptype == TokenType.DOT:
        return None                     # db.fn(: after a dot, any word is a name
    if not quoted and upper in _mysql_lists().RESERVED_WORDS:
        return upper                    # IN (, OVER (, IF (, CAST's DECIMAL(
    pword = _word(prev)
    if enclosing == _COLUMNS_GROUP:
        return upper                    # JSON_TABLE column types: VARCHAR(40)
    if pword in ("AS", "RETURNING"):
        return upper                    # CAST(… AS DATETIME(6)), AS dt (a, b)
    if ptype == TokenType.R_PAREN:
        return upper                    # (subquery) dt (a, b); MATCH (…) AGAINST (
    if pword in ("WITH", "RECURSIVE"):
        return upper                    # WITH cte (a, b) AS (…)
    if ptype == TokenType.COMMA:
        close = close_of.get(i)
        if close is not None and close + 2 < len(tokens) \
                and _word(tokens[close + 1]) == "AS" \
                and tokens[close + 2].token_type == TokenType.L_PAREN:
            return upper                # WITH a AS (…), b (x) AS (…)
        if enclosing == "CONVERT":
            return upper                # CONVERT(x, DATETIME(6))
    if not quoted and upper == "COLUMNS" and ptype in _STRINGS:
        return _COLUMNS_GROUP           # JSON_TABLE(j, '$[*]' COLUMNS (
    if not quoted and upper in ("ANY", "SOME") and ptype in _COMPARE \
            and i + 1 < len(tokens) \
            and _word(tokens[i + 1]) in ("SELECT", "WITH", "TABLE", "("):
        return upper                    # x = ANY (SELECT …): a subquery
    return None


def _mysql_lists():
    from truequery.adapters import mysql_builtins
    return mysql_builtins


_VERSION = re.compile(r"([0-9]+)\.([0-9]+)(?:\.([0-9]+))?")


def _version(text: str) -> tuple[int, int, int] | None:
    m = _VERSION.match(str(text or ""))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)) if m else None


def _series(text: str) -> tuple[int, int] | None:
    v = _version(text)
    return v[:2] if v else None


@functools.lru_cache(maxsize=16)
def mysql_builtins_for(server_version: str | None) -> frozenset[str]:
    """MySQL's built-in function names on a server of this version. A
    version of a release series mysql_builtins.py covers (from MySQL's
    manuals and probes of real servers) gets its own list; one between two
    of them (9.2 to 9.6, between 9.1 and 9.7) gets only the names both
    have; one older than all of them, or unreadable (""), only the names
    every one has; one newer than all of them, the newest's. The lists
    are per release series; a name a manual marks as introduced in a
    patch release is left out below that release. The functions MySQL
    moved into its own components (COMPONENT_FUNCTIONS: MD5, SHA, SHA1)
    are on every list. With no version (None:
    the checks made before connecting) every name any of them has: the
    adapter checks the query again with the server's version before it
    runs it."""
    lists = _mysql_lists()
    every = lists.BUILTIN_FUNCTIONS
    if server_version is None:
        return every
    by = {_series(v): lacks for v, lacks in lists.NOT_BUILTIN_IN.items()}
    have = sorted(by)
    full = _version(server_version)
    mine = full[:2] if full else None
    if mine is None or mine < have[0]:
        out = every.difference(*by.values())
    elif mine in by:
        out = every - by[mine]
    elif mine > have[-1]:
        out = every - by[have[-1]]
    else:
        lower = max(v for v in have if v < mine)
        higher = min(v for v in have if v > mine)
        out = every - by[lower] - by[higher]
    return out - {name for name, since in lists.INTRODUCED.items()
                  if full is None or full < _version(since)}


def _how_to_allow(extra: str = "") -> str:
    from truequery import settings
    return (f"If you trust it, add it to mysql_functions in "
            f"{settings.user_config_label()} (your own config, not the "
            f"project's){extra}.")


def _shown(name: str, quoted: bool) -> str:
    return "`" + name.replace("`", "``") + "`" if quoted else name


def _mysql_call_refusal(sql: str, server_version: str | None = None) -> str | None:
    """Refuse a call to anything but MySQL's built-in functions (and the
    owner's `mysql_functions`), reading names the way MySQL resolves them:
    a name in backticks, or a whitespace-sensitive built-in with a space
    before `(`, calls a stored or loadable function of that name. Only an
    ASCII name can be a built-in: MySQL compares names without Python's
    Unicode case rules (`ſum` isn't SUM)."""
    try:
        tokens = list(sqlglot.tokenize(sql, read="mysql"))
    except (SqlglotError, ValueError, RecursionError):
        return "the query couldn't be parsed as mysql SQL"
    close_of: dict[int, int] = {}
    stack: list[int] = []
    for i, tok in enumerate(tokens):
        if tok.token_type == TokenType.L_PAREN:
            stack.append(i)
        elif tok.token_type == TokenType.R_PAREN and stack:
            close_of[stack.pop()] = i
    lists = _mysql_lists()
    builtins = mysql_builtins_for(server_version)
    extras: frozenset[str] | None = None
    groups: list[str | None] = []
    for i, tok in enumerate(tokens):
        if tok.token_type == TokenType.R_PAREN:
            if groups:
                groups.pop()
            continue
        if tok.token_type != TokenType.L_PAREN:
            continue
        enclosing = groups[-1] if groups else None
        found = _call_name(sql, tokens, i)
        if found is None:
            groups.append(None)
            continue
        name, quoted, spaced, start = found
        # A non-ASCII name matches no built-in, reserved word or grammar
        # word; the owner's list still compares it upper-cased.
        upper = name.upper() if name.isascii() else "\0" + name
        prev = _token_before(tokens, i, start)
        group = _grammar_context(upper, quoted, prev, enclosing, tokens, i,
                                 close_of)
        groups.append(group if group is not None else
                      (None if quoted else upper))
        if group is not None:
            continue
        low = name.lower()
        if _matches(low, _FUNCS_ALL_DIALECTS) or _matches(low, _FUNCS_MYSQL):
            return (f"the function {low} isn't allowed (it has side effects "
                    "or reads outside the database)")
        if prev is not None and prev.token_type == TokenType.DOT:
            return ("a stored function call (schema.function()) isn't "
                    "allowed: it can run anything")
        if not quoted and not spaced and upper in builtins:
            continue
        if not quoted and upper in builtins \
                and upper not in lists.SPACE_SENSITIVE:
            continue   # a space doesn't matter for this built-in
        if extras is None:
            from truequery import project, settings
            try:
                extras = settings.mysql_functions()
            except project.ConfigError as exc:
                extras = frozenset()
                unreadable = (" The list of functions you allow can't be "
                              f"read: {exc}")
            else:
                unreadable = ""
        if name.upper() in extras:
            continue
        shown = _shown(name, quoted)
        if quoted:
            return (f"the query calls {shown}() with its name in backticks, "
                    "so MySQL would look for a stored or loadable function "
                    "of that name instead of a built-in; TrueQuery won't run "
                    "it. Write built-in functions without backticks. "
                    + (unreadable.strip() or _how_to_allow()))
        if upper in builtins:
            return (f"the query has a space between {name} and its "
                    f"parenthesis, so MySQL would look for a stored or "
                    f"loadable function named {name} instead of the built-in; "
                    f"TrueQuery won't run it. Write {name}( with no space."
                    + unreadable)
        if not name.isascii():
            return (f"the query calls {name}(), whose name has a character "
                    "that isn't plain ASCII (a no-break space or a letter "
                    "that only looks like a Latin one, for example), so it "
                    "isn't one of MySQL's built-in functions; TrueQuery won't "
                    "run it. " + (unreadable.strip() or _how_to_allow()))
        if upper in lists.BUILTIN_FUNCTIONS and server_version is not None:
            which = (f"MySQL {server_version}" if server_version
                     else "its version couldn't be read")
            return (f"the query calls {name}(), which TrueQuery can't "
                    "confirm is a built-in function on this server "
                    f"({which}), so it won't run it. "
                    + (unreadable.strip() or _how_to_allow()))
        return (f"the query calls {name}(), which isn't one of MySQL's "
                "built-in functions, so TrueQuery won't run it. "
                + (unreadable.strip() or _how_to_allow()))
    return None


def _postgres_escaped_name(sql: str) -> str | None:
    """Postgres reads `U&"pg\\005fread_file"` as the name pg_read_file (a
    Unicode escape); sqlglot reads `U & "…"`, so the name would never be
    checked. Refused: the name can be written plainly."""
    try:
        tokens = list(sqlglot.tokenize(sql, read="postgres"))
    except (SqlglotError, RecursionError, ValueError):
        return None   # the parse below refuses it
    for u, amp, name in zip(tokens, tokens[1:], tokens[2:]):
        if (u.text in ("U", "u") and amp.token_type == TokenType.AMP
                and name.token_type == TokenType.IDENTIFIER
                and amp.start == u.end + 1 and name.start == amp.end + 1):
            return ('a name written as U&"…" (with Unicode escapes) isn\'t '
                    "allowed: write the name plainly")
    return None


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


def check_readonly(sql: str, dialect: str, *,
                   server_version: str | None = None) -> GateResult:
    """Let one read-only statement through; refuse everything else.
    `server_version` (MySQL only): the connected server's version, so
    only that version's built-in functions pass; the MySQL adapter gives
    it on every query it runs."""
    if not isinstance(sql, str) or not sql.strip():
        return _refused("there is no query to run")
    d = _DIALECT_ALIASES.get(str(dialect or "").lower(), str(dialect or "").lower())
    try:
        sqlglot.Dialect.get_or_raise(d)
    except (ValueError, SqlglotError):
        return _refused("unknown SQL dialect")
    if d == "postgres":
        why = _postgres_escaped_name(sql)
        if why:
            return _refused(why)
    if d == "mysql":
        sql, why = mysql_text(sql)
        if sql is None:
            return _refused(why)
        if not sql.strip():
            return _refused("there is no query to run")
        why = _mysql_word_refusal(sql)
        if why:
            return _refused(why)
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
        if isinstance(node, exp.Pivot) and not node.args.get("unpivot"):
            return _refused(_PIVOT_REFUSED)
        for cls, words in _REFUSED_NODES:
            if isinstance(node, cls):
                return _refused(f"{words} isn't allowed: {_ALLOWED}")

    if not isinstance(root, (exp.Select, exp.SetOperation)):
        name = next((v for k, v in _ROOT_NAMES.items() if isinstance(root, k)),
                    None)
        if name is None:
            return _refused(f"this statement isn't a SELECT: {_ALLOWED}")
        return _refused(f"{name} isn't allowed: {_ALLOWED}")

    if d == "mysql":
        why = _mysql_tree_refusal(root)
        if why:
            return _refused(why)

    for node in root.walk():
        if isinstance(node, exp.Func):
            names = _func_names(node)
            for name in sorted(names):
                hit = _matches(name, _FUNCS_ALL_DIALECTS)
                if hit is None and d == "duckdb":
                    hit = _matches(name, _FUNCS_DUCKDB)
                if hit is None and d == "mysql":
                    hit = _matches(name, _FUNCS_MYSQL)
                if hit is not None:  # `name` matched the list: a function name, not data
                    return _refused(
                        f"the function {name} isn't allowed (it has side "
                        "effects or reads outside the database)")
        if d == "duckdb" and isinstance(node, exp.Table) and _string_literal_table(node, sql):
            return _refused(
                "a file named as a table isn't allowed (DuckDB would read "
                "the file); query a table in the database")
    if d == "mysql":
        why = _mysql_call_refusal(sql, server_version)
        if why:
            return _refused(why)
    return GateResult(True, "one read-only SELECT")
