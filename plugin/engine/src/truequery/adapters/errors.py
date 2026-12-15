"""Driver errors with no data in them.

Databases quote cell values in their errors (`invalid input syntax for type
integer: "alice@example.com"`, `Key (email)=(alice@example.com) already
exists`, MySQL's `Duplicate entry 'alice@example.com' for key …`) and
echo the query (`LINE 1: SELECT …`, MySQL's `near 'SELECT …' at line 1`).
`scrub` keeps what helps fix the query, the error class and the SQLSTATE or
error code, and removes the values, so an error can go to the terminal,
the receipt, MCP output and evidence without carrying data or text an
attacker put in a cell.
"""

from __future__ import annotations

import re

MAX_SCRUBBED_CHARS = 300

# Everything after one of these is detail that quotes rows or the query.
_TAIL_MARKERS = re.compile(r"\b(?:DETAIL|HINT|CONTEXT)\s*:", re.IGNORECASE)
# `LINE 3: select …` and the caret line under it: the query, echoed.
_LINE_ECHO = re.compile(r"\bLINE\s+\d+\s*:.*", re.IGNORECASE | re.DOTALL)
# Postgres's `Key (email)=(alice@example.com)`: values in parentheses.
_KEY_FRAGMENT = re.compile(r"\bKey\s*\(.*", re.DOTALL)
# Balanced quoted runs; a doubled quote inside is an escaped quote.
_QUOTED = (
    re.compile(r'"(?:[^"]|"")*"'),
    re.compile(r"'(?:[^']|'')*'"),
    re.compile(r"`(?:[^`]|``)*`"),
    re.compile(r"«[^»]*»"),
)
# A quote left over (an unterminated value): drop it and everything after.
_STRAY_QUOTE = re.compile(r"[\"'`«»].*", re.DOTALL)


class AdapterError(Exception):
    """A database could not be opened or a query could not be run. The
    message is always safe to show: no values, no query text."""


class DriverMissing(AdapterError):
    """The database's driver isn't installed (the message says which extra
    installs it). Stops a run: exit 2."""


class RoleRefused(AdapterError):
    """The connection's role can write (or its MySQL user can do more than
    read) and the person's own config doesn't allow it. Stops a run: exit 2. `role` is the
    `RoleCheckResult`."""

    def __init__(self, message: str, *, role=None) -> None:
        super().__init__(message)
        self.role = role


class ServerUnsupported(AdapterError):
    """The server isn't one TrueQuery supports (MariaDB behind a `kind:
    mysql` connection). Stops a run: exit 2."""


class ConfigRefused(AdapterError):
    """The connection's settings stop it before anything connects:
    `allow_write_role: true` in DATA.md (no longer read), or an
    `allow_write_role` in the user's own config that TrueQuery can't read.
    Like a refused role, it stops the run (exit 2)."""


class QueryRefused(AdapterError):
    """The read-only gate refused the query before it reached the database."""


class QueryFailed(AdapterError):
    """The database raised an error; the message is `scrub`bed. `unknown`
    is what `unknown_name` found in it."""

    def __init__(self, message: str, *, code: str | None = None,
                 unknown: tuple[str, str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.unknown = unknown


class QueryTimeout(QueryFailed):
    """The query ran past `timeout_ms` and was stopped."""


def _is_mysql(exc: BaseException) -> bool:
    return type(exc).__module__.split(".")[0] == "pymysql"


def error_code(exc: BaseException) -> str | None:
    """The SQLSTATE (Postgres drivers) or engine error code, when the
    exception carries one: for MySQL (PyMySQL), the error number."""
    if _is_mysql(exc):
        args = getattr(exc, "args", ())
        if args and isinstance(args[0], int) and 0 < args[0] < 100_000:
            return str(args[0])
        return None
    for attr in ("sqlstate", "pgcode"):
        val = getattr(exc, attr, None)
        if isinstance(val, str) and re.fullmatch(r"[0-9A-Z]{5}", val):
            return val
    diag = getattr(exc, "diag", None)
    val = getattr(diag, "sqlstate", None)
    if isinstance(val, str) and re.fullmatch(r"[0-9A-Z]{5}", val):
        return val
    name = getattr(exc, "sqlite_errorname", None)
    if isinstance(name, str) and re.fullmatch(r"SQLITE_[A-Z_]+", name):
        return name
    return None


# MySQL's `… near 'SELECT …' at line 1`: the query, echoed.
_MYSQL_NEAR = re.compile(r"\bnear\b.*", re.IGNORECASE | re.DOTALL)
# MySQL puts values between quotes without escaping the quotes inside them
# (`Duplicate entry 'O'Brien' for key …`), so balanced runs can't find
# where a value ends: everything from the first quote to the last goes.
# The message's own contractions (`Can't`, `doesn't`) aren't quotes.
_MYSQL_QUOTED_SPAN = re.compile(r"[\"'`].*[\"'`]", re.DOTALL)
_CONTRACTION = re.compile(r"(?<=[A-Za-z])(n't|'s|'re|'ve|'ll)\b")
# Some messages carry a value as a bare number (`Longitude 1634627136.000000
# is out of range`): every number that isn't part of a name goes too.
_MYSQL_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?!\w|\.\d)")
_APOSTROPHE = "\u2019"
# Error numbers whose whole message is text someone wrote (SIGNAL in a
# routine or trigger): never shown.
_MYSQL_USER_TEXT = {"1644": "a routine or trigger raised an error (SIGNAL)"}


def scrub_text(message: str, *, mysql: bool = False) -> str:
    """`message` without quoted values, detail sections, query echoes and
    `Key (…)=(…)` fragments, on one line. `mysql=True` applies MySQL's
    rules first: the `near '…'` echo, everything between the first and the
    last quote, and every bare number go."""
    text = str(message or "")
    if mysql:
        text = _MYSQL_NEAR.sub("", text)
        text = _CONTRACTION.sub(lambda m: m.group(1).replace("'", _APOSTROPHE),
                                text)
        text = _MYSQL_QUOTED_SPAN.sub("(…)", text)
        text = _MYSQL_NUMBER.sub("…", text)
    m = _TAIL_MARKERS.search(text)
    if m:
        text = text[:m.start()]
    text = _LINE_ECHO.sub("", text)
    text = _KEY_FRAGMENT.sub("", text)
    for pattern in _QUOTED:
        text = pattern.sub("(…)", text)
    text = _STRAY_QUOTE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" :;,.-")
    if mysql:
        text = text.replace(_APOSTROPHE, "'")
    if len(text) > MAX_SCRUBBED_CHARS:
        text = text[:MAX_SCRUBBED_CHARS].rstrip() + " …"
    return text


# MySQL's ER_BAD_FIELD_ERROR (`Unknown column 'o.custid' in 'field list'`)
# and ER_NO_SUCH_TABLE (`Table 'shop.odrers' doesn't exist`).
_MYSQL_UNKNOWN = {"1054": ("column", re.compile(r"\AUnknown column '(.+?)' in '")),
                  "1146": ("table", re.compile(r"\ATable '(.+)' doesn't exist"))}
_SQLITE_UNKNOWN = re.compile(r"\Ano such (table|column): (.+)\Z")


def unknown_name(exc: BaseException, sql: str) -> tuple[str, str] | None:
    """("table" or "column", the name) when the database says the query
    names something that doesn't exist. Only a name the query itself
    holds: whatever else an error quotes stays out."""
    if _is_mysql(exc):
        kind, pattern = _MYSQL_UNKNOWN.get(error_code(exc) or "", ("", None))
        args = getattr(exc, "args", ())
        m = pattern.search(str(args[1])) if pattern and len(args) > 1 else None
        name = m.group(1) if m else ""
    else:
        m = _SQLITE_UNKNOWN.search(str(exc))
        kind, name = m.groups() if m else ("", "")
    last = name.rpartition(".")[2]
    return (kind, name) if last and last.lower() in sql.lower() else None


def scrub(exc: BaseException) -> str:
    """`<ErrorClass> [<SQLSTATE or code>]: <message without values>`."""
    head = type(exc).__name__
    code = error_code(exc)
    if code:
        head += f" [{code}]"
    if _is_mysql(exc):
        # PyMySQL's str() is the (number, message) tuple: use the message.
        args = getattr(exc, "args", ())
        msg = args[1] if len(args) > 1 and isinstance(args[1], str) else (
            args[0] if len(args) == 1 and isinstance(args[0], str) else "")
        body = _MYSQL_USER_TEXT.get(code or "") or scrub_text(msg, mysql=True)
        return f"{head}: {body}" if body else head
    body = scrub_text(str(exc))
    return f"{head}: {body}" if body else head
