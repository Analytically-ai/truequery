"""`errors.scrub`: messages that print their input without quotes, long
and odd messages, and the parts of a message that stay because they help
fix the query.

Postgres shapes as psycopg reports them (the live ones run in CI's
Postgres job, `test_postgres_error_scrub.py`); real DuckDB errors."""

from __future__ import annotations

import time

import pytest

from truequery.adapters import errors

from test_error_scrub_every_db import PLANTED, _PgError, _PgErrorNoDiag, _raised

EMAIL = "alice.smith@example.com"
TOKEN = "sk_" "live_51HxQ2abcDEF"
URL = "https://intra.example/x?id=a1b2"

# -- Postgres: input printed without quotes ------------------------------------------

BARE = [
    # regoper / regoperator: `operator does not exist: <the input>`
    ("operator does not exist: {v}", "42883", "operator does not exist: (…)"),
    ("operator does not exist: {v}(integer,integer)", "42883",
     "operator does not exist: (…)"),
    ("more than one operator named {v}", "42725", "more than one operator named (…)"),
    # Names with too many parts, from any reg* input or a name in a string.
    ("cross-database references are not implemented: {v}", "0A000",
     "cross-database references are not implemented: (…)"),
    ("improper qualified name (too many dotted names): {v}", "42601",
     "improper qualified name (too many dotted names): (…)"),
    ("improper relation name (too many dotted names): {v}", "42601",
     "improper relation name (too many dotted names): (…)"),
    ("improper %TYPE reference (too many dotted names): {v}", "42601",
     "improper %TYPE reference (too many dotted names): (…)"),
]


@pytest.mark.parametrize("value", [EMAIL, TOKEN, URL, f"x.{PLANTED}.y",
                                   "10.0.0.1", "a.b.c.d.e", "text=integer"])
@pytest.mark.parametrize("message,code,said", BARE)
def test_postgres_input_printed_bare_is_not_shown(message, code, said, value):
    msg = message.format(v=value)
    for exc in (_PgError(msg, code), _PgErrorNoDiag(msg + "\nHINT:  x", code)):
        text = errors.scrub(exc, sql="SELECT note::regoper FROM shop.users")
        assert text.endswith(": " + said), text
        for part in value.replace("@", ".").replace("/", ".").split("."):
            if len(part) > 2:
                assert part not in text, text


@pytest.mark.parametrize("message,kept", [
    ("operator does not exist: text = integer", None),
    ("operator does not exist: - text", None),
    ("operator does not exist: integer[] @> text", None),
    ("operator does not exist: timestamp without time zone > character varying", None),
    ("operator does not exist: double precision pg_catalog.+ boolean", None),
    ("operator is not unique: unknown + unknown", None),
    ("more than one operator named +", None),
    ("more than one operator named pg_catalog.||", None),
    # A type the query names (a custom type) stays; one it doesn't, doesn't.
    ("operator does not exist: shop.mood = integer", None),
    ("operator does not exist: shop.secret = integer",
     "operator does not exist: (…)"),
    ("cross-database references are not implemented: otherdb.shop.users", None),
    ("cross-database references are not implemented: otherdb.shop.alice",
     "cross-database references are not implemented: (…)"),
    ("improper qualified name (too many dotted names): a.shop.users.note", None),
])
def test_postgres_operator_and_name_errors_stay_useful(message, kept):
    sql = "SELECT a.shop.users.note FROM otherdb.shop.users WHERE m::shop.mood = 1"
    text = errors.scrub(_PgError(message + "\nHINT:  No operator", "42883"), sql=sql)
    assert text == "_PgError [42883]: " + (kept or message), text


# -- long and odd messages ------------------------------------------------------------

def _fast(fn, bound=0.5):
    start = time.perf_counter()
    out = fn()
    took = time.perf_counter() - start
    assert took < bound, f"took {took:.2f} s"
    return out


@pytest.mark.parametrize("message", [
    "Conversion Error: Could not convert string '" + "\n" * 100_000
    + f"{PLANTED}' to INT32\n\nLINE 1: SELECT CAST(v AS INTEGER) FROM t\n ^",
    "Conversion Error: Could not convert string 'x' to INT32" + "\n" * 100_000
    + "\nLINE 1: SELECT CAST(v AS INTEGER) FROM t\n               ^^^ ",
    "\n \n" * 50_000 + PLANTED,
    "CONTEXT: " * 50_000 + PLANTED,
    "LINE " * 50_000 + PLANTED,
    " " * 100_000 + "VARCHAR(" + "1" * 50_000,
])
def test_long_messages_are_quick_and_carry_no_value(message):
    text = _fast(lambda: errors.scrub(_PgErrorNoDiag(message, "22P02"),
                                      sql="SELECT CAST(v AS INTEGER) FROM t"))
    assert PLANTED not in text
    text = _fast(lambda: errors.scrub_text(message, mysql=True))
    assert PLANTED not in text


def test_a_long_cell_through_real_duckdb_is_quick():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE t (v VARCHAR)")
    con.execute("INSERT INTO t VALUES (?)", ["\n" * 100_000 + PLANTED])
    sql = "SELECT CAST(v AS INTEGER) FROM t"
    exc = _raised(lambda: con.execute(sql).fetchall())
    assert PLANTED not in _fast(lambda: errors.scrub(exc, sql=sql))


def test_a_long_query_is_quick():
    sql = "SELECT " + "'/*', " * 100_000 + "custid FROM t -- " + "/*" * 50_000
    exc = _PgError('column "custid" does not exist', "42703")
    text = _fast(lambda: errors.scrub(exc, sql=sql))
    assert text.endswith('column "custid" does not exist')


def test_a_value_past_the_length_cap_is_not_shown():
    # The message is cut to a length before anything else; the part after
    # the last quote that's still there may be inside the value.
    message = ("Could not convert string 'a'b" + PLANTED + "y" * 20_000
               + "' to INT32")
    text = errors.scrub_text(message)
    assert PLANTED not in text and "yyy" not in text
    assert text.startswith("Could not convert string")


@pytest.mark.parametrize("message", [
    "bad \x00\ue000\x00 thing",
    "VARCHAR(10) " * 8_000 + PLANTED + " 12345",
    "\x00" * 50 + "\ue000" * 50,
])
def test_odd_messages_never_raise(message):
    text = errors.scrub(_PgErrorNoDiag(message, "XX000"))
    assert text.startswith("_PgErrorNoDiag [XX000]")
    assert "12345" not in text


def test_scrub_never_raises_and_never_shows_the_raw_text(monkeypatch):
    def broken(*_a, **_k):
        raise IndexError("boom")
    monkeypatch.setattr(errors, "_wipe_numbers", broken)
    exc = _PgErrorNoDiag(f"invalid input syntax for type integer: '{PLANTED}'",
                         "22P02")
    text = errors.scrub(exc)
    assert PLANTED not in text and text.startswith("_PgErrorNoDiag [22P02]: ")
    assert errors.SCRUB_FAILED in text
    assert PLANTED not in errors.scrub_text(f"x '{PLANTED}' 12")


def test_raise_at_connect_is_not_shown():
    # A login event trigger (Postgres 17) that raises: the connection fails
    # with the trigger's text.
    msg = (f'connection to server at "db" failed: ERROR:  {PLANTED} alice@x\n'
           "CONTEXT:  PL/pgSQL function login_check() line 3 at RAISE")
    for exc in (_PgErrorNoDiag(msg, None), _PgErrorNoDiag(msg, "P0001")):
        text = errors.scrub(exc, connecting=True)
        assert PLANTED not in text and "alice" not in text
        assert text.endswith(errors.PG_USER_TEXT)
    plain = _PgErrorNoDiag('connection to server at "db" failed: FATAL:  password '
                           'authentication failed for user "tq_ro"', None)
    assert "password authentication failed" in errors.scrub(plain, connecting=True)


# -- what stays because it helps -------------------------------------------------------

@pytest.fixture
def duck():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TYPE mood AS ENUM ('ok', 'sad')")
    con.execute("CREATE TABLE orders (id INT, cust_id INT, v VARCHAR)")
    con.execute("INSERT INTO orders VALUES (1, 2, ?)", [f"a'{PLANTED}'b"])
    yield con
    con.close()


def _duck(con, sql):
    return errors.scrub(_raised(lambda: con.execute(sql).fetchall()), sql=sql)


@pytest.mark.parametrize("sql,said", [
    ("SELECT * FROM ordrs",
     'CatalogException: Catalog Error: Table with name ordrs does not exist. '
     'Did you mean "orders"?'),
    ("SELECT lowr(v) FROM orders",
     'CatalogException: Catalog Error: Scalar Function with name lowr does not '
     'exist. Did you mean "lower"?'),
    ("SELECT custid FROM orders",
     'BinderException: Binder Error: Referenced column "custid" not found in '
     'FROM clause. Candidate bindings: "cust_id"'),
    ("SELECT o.custid FROM orders o",
     'BinderException: Binder Error: Table "o" does not have a column named '
     '"custid". Candidate bindings: "cust_id", "id"'),
    ("SELECT x.v FROM orders",
     'BinderException: Binder Error: Referenced table "x" not found. '
     'Candidate tables: "orders"'),
    ("SELECT regexp_matches(v, 'x', v) FROM orders",
     'BinderException: Binder Error: The "options" argument in function '
     '"regexp_matches" must be a constant expression'),
    ("SELECT CAST(v AS mood) FROM orders",
     "ConversionException: Conversion Error: Could not convert string (…) to "
     "ENUM when casting from source column v"),
    ("SELECT to_base(1, 99)", "InvalidInputException: " + errors.DUCKDB_USER_TEXT),
])
def test_duckdb_messages_keep_what_helps(duck, sql, said):
    text = _duck(duck, sql)
    assert text == said
    assert PLANTED not in text


def test_duckdb_suggestions_only_with_a_kept_first_line(duck):
    exc = _raised(lambda: duck.execute("SELECT custid FROM orders").fetchall())
    assert "cust_id" not in errors.scrub(exc)        # no query: no names
    assert "cust_id" not in errors.scrub(exc, sql="SELECT 1")


def test_duckdb_generic_input_error_names_the_likely_sources():
    for word in ("regular expression", "JSON path", "format string", "error()"):
        assert word in errors.DUCKDB_USER_TEXT


def test_csv_errors_keep_the_line_number(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    bad = tmp_path / "bad.csv"
    bad.write_text(f'a,b\n1,2\n"{PLANTED},4\n', encoding="utf-8")
    con = duckdb.connect(":memory:")
    sql = f"SELECT * FROM read_csv('{bad}', header=true, columns={{'a':'INT','b':'INT'}})"
    text = errors.scrub(_raised(lambda: con.execute(sql).fetchall()))
    assert "CSV Error on Line: 3" in text and PLANTED not in text

    class InvalidInputException(Exception):
        pass
    InvalidInputException.__module__ = "duckdb"
    exc = InvalidInputException(
        f"Invalid Input Error: CSV Error on Line: 7\nOriginal Line: alice,{PLANTED}\n"
        "Expected Number of Columns: 2 Found: 3")
    text = errors.scrub(exc)
    assert text == ("InvalidInputException: Invalid Input Error: CSV Error (the "
                    "file doesn't parse as CSV)")
    exc = InvalidInputException(
        f'Invalid Input Error: Error when sniffing file "/x/{PLANTED}.csv".\nIt was not')
    assert errors.scrub(exc) == ("InvalidInputException: Invalid Input Error: the "
                                 "CSV file's format couldn't be detected")


def test_encoding_names_stay():
    exc = _PgError('invalid byte sequence for encoding "UTF8": 0xc3 0x28', "22021")
    assert errors.scrub(exc) == (
        '_PgError [22021]: invalid byte sequence for encoding "UTF8": …')
    exc = _PgError('character with byte sequence 0xe2 0x82 0xac in encoding "UTF8" '
                   'has no equivalent in encoding "LATIN1"', "22P05")
    assert errors.scrub(exc) == (
        '_PgError [22P05]: character with byte sequence … in encoding "UTF8" has '
        'no equivalent in encoding "LATIN1"')
