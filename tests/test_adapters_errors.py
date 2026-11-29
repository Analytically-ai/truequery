"""`adapters.errors.scrub`: a driver error keeps its class and code and
loses every value, on real sqlite3 and DuckDB errors and on Postgres
message text (no server in these tests)."""

from __future__ import annotations

import sqlite3

import pytest

from truequery.adapters import errors

VALUE = "alice@example.com"


def _raised(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError("expected an error")


@pytest.fixture
def lite():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE u (id INTEGER PRIMARY KEY, email TEXT UNIQUE)")
    con.execute("INSERT INTO u VALUES (1, ?)", (VALUE,))
    yield con
    con.close()


@pytest.fixture
def duck():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE u (id INTEGER PRIMARY KEY, email VARCHAR UNIQUE)")
    con.execute("INSERT INTO u VALUES (1, ?)", [VALUE])
    yield con
    con.close()


def test_sqlite_unique_violation(lite):
    exc = _raised(lambda: lite.execute("INSERT INTO u VALUES (2, ?)", (VALUE,)))
    text = errors.scrub(exc)
    assert text.startswith("IntegrityError [SQLITE_CONSTRAINT_UNIQUE]")
    assert VALUE not in text


def test_sqlite_syntax_errors(lite):
    for sql in (f"SELECT * FRM u WHERE email = '{VALUE}'",
                f"SELECT '{VALUE}",
                f"SELECT * FROM u WHERE email = {VALUE}"):
        text = errors.scrub(_raised(lambda: lite.execute(sql)))
        assert text.startswith("OperationalError [SQLITE_ERROR]")
        assert VALUE not in text and "alice" not in text and "example" not in text


def test_sqlite_value_as_identifier(lite):
    text = errors.scrub(_raised(lambda: lite.execute(f'SELECT "{VALUE}" FROM nope')))
    assert VALUE not in text


def test_duckdb_cast_error(duck):
    exc = _raised(lambda: duck.execute("SELECT CAST(email AS INTEGER) FROM u"))
    assert VALUE in str(exc)  # the raw message does carry it
    text = errors.scrub(exc)
    assert text.startswith("ConversionException: Conversion Error")
    assert VALUE not in text and "LINE" not in text


def test_duckdb_cast_to_date(duck):
    exc = _raised(lambda: duck.execute("SELECT CAST(email AS DATE) FROM u"))
    assert VALUE not in errors.scrub(exc)


def test_duckdb_unique_violation(duck):
    exc = _raised(lambda: duck.execute("INSERT INTO u VALUES (2, ?)", [VALUE]))
    text = errors.scrub(exc)
    assert text.startswith("ConstraintException")
    assert VALUE not in text


def test_duckdb_syntax_error(duck):
    exc = _raised(lambda: duck.execute(f"SELECT * FRM u WHERE email = '{VALUE}'"))
    text = errors.scrub(exc)
    assert text.startswith("ParserException")
    assert VALUE not in text and "LINE" not in text


class _PgError(Exception):
    """Stands in for a psycopg error: the message and a `sqlstate`."""

    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


POSTGRES_MESSAGES = [
    ('invalid input syntax for type integer: "alice@example.com"\n'
     "LINE 1: SELECT 'alice@example.com'::int\n"
     "               ^", "22P02"),
    ('duplicate key value violates unique constraint "users_email_key"\n'
     "DETAIL:  Key (email)=(alice@example.com) already exists.", "23505"),
    ('syntax error at or near "alice@example.com"\n'
     "LINE 1: SELECT * FROM users WHERE email = alice@example.com\n"
     "                                          ^", "42601"),
    ('new row for relation "users" violates check constraint "c"\n'
     "DETAIL:  Failing row contains (7, alice@example.com).", "23514"),
    ("value too long for type character varying(5)\n"
     "CONTEXT:  COPY users, line 1, column email: \"alice@example.com\"", "22001"),
    ("insert or update on table \"orders\" violates foreign key constraint\n"
     "HINT: look at alice@example.com", "23503"),
    ("Key (email)=(alice@example.com) is duplicated.", "23505"),
    ("invalid input value for enum mood: «alice@example.com»", "22P02"),
    ("unterminated: 'alice@example.com", "XX000"),
]


@pytest.mark.parametrize("message,sqlstate", POSTGRES_MESSAGES)
def test_postgres_messages(message, sqlstate):
    text = errors.scrub(_PgError(message, sqlstate))
    assert text.startswith(f"_PgError [{sqlstate}]")
    assert VALUE not in text and "alice" not in text
    assert "DETAIL" not in text and "LINE" not in text and "HINT" not in text


def test_keeps_what_helps():
    text = errors.scrub(_PgError(
        'invalid input syntax for type integer: "alice@example.com"', "22P02"))
    assert text == "_PgError [22P02]: invalid input syntax for type integer: (…)"


def test_long_message_is_capped():
    text = errors.scrub(RuntimeError("x " * 1000))
    assert len(text) < errors.MAX_SCRUBBED_CHARS + 40
