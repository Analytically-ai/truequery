"""Driver errors with no data in them.

Databases quote cell values in their errors (`invalid input syntax for type
integer: "alice@example.com"`, `Key (email)=(alice@example.com) already
exists`) and echo the query (`LINE 1: SELECT …`). `scrub` keeps what helps
fix the query, the error class and the SQLSTATE or error code, and removes
the values, so an error can go to the terminal, the receipt, MCP output and
evidence without carrying data or text an attacker put in a cell.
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


class QueryRefused(AdapterError):
    """The read-only gate refused the query before it reached the database."""


class QueryFailed(AdapterError):
    """The database raised an error; the message is `scrub`bed."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class QueryTimeout(QueryFailed):
    """The query ran past `timeout_ms` and was stopped."""


def error_code(exc: BaseException) -> str | None:
    """The SQLSTATE (Postgres drivers) or engine error code, when the
    exception carries one."""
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


def scrub_text(message: str) -> str:
    """`message` without quoted values, detail sections, query echoes and
    `Key (…)=(…)` fragments, on one line."""
    text = str(message or "")
    m = _TAIL_MARKERS.search(text)
    if m:
        text = text[:m.start()]
    text = _LINE_ECHO.sub("", text)
    text = _KEY_FRAGMENT.sub("", text)
    for pattern in _QUOTED:
        text = pattern.sub("(…)", text)
    text = _STRAY_QUOTE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" :;,.-")
    if len(text) > MAX_SCRUBBED_CHARS:
        text = text[:MAX_SCRUBBED_CHARS].rstrip() + " …"
    return text


def scrub(exc: BaseException) -> str:
    """`<ErrorClass> [<SQLSTATE or code>]: <message without values>`."""
    head = type(exc).__name__
    code = error_code(exc)
    if code:
        head += f" [{code}]"
    body = scrub_text(str(exc))
    return f"{head}: {body}" if body else head
