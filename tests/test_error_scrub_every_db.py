"""`errors.scrub` on every database: no cell value survives, whatever the
value holds, and the message still says what went wrong.

Real errors from DuckDB and SQLite (made to happen here), Postgres error
shapes as psycopg reports them (the live ones run in CI's Postgres job,
`test_postgres_adapter.py`)."""

from __future__ import annotations

import random
import sqlite3

import pytest

from truequery.adapters import errors

PLANTED = "PLANTEDWORDALICE"
NUMBER = "987654321098"
QUOTED_VALUE = f"a' {PLANTED} 'b"          # two quotes in one value
DQUOTED_VALUE = f'x" {PLANTED} "y'


def _raised(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError("expected an error")


@pytest.fixture
def duck():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE users (id INT, note VARCHAR, big BIGINT, d VARCHAR)")
    con.execute("INSERT INTO users VALUES (1, ?, ?, ?)",
                [QUOTED_VALUE, int(NUMBER), f"2024-13-45 {PLANTED}"])
    yield con
    con.close()


def _duck(con, sql):
    return errors.scrub(_raised(lambda: con.execute(sql).fetchall()), sql=sql)


# -- DuckDB: values in errors ---------------------------------------------------

def test_duckdb_value_with_two_quotes(duck):
    text = _duck(duck, "SELECT CAST(note AS INTEGER) FROM users")
    assert PLANTED not in text
    assert text.startswith("ConversionException: Conversion Error: Could not convert string")


def test_duckdb_value_with_two_quotes_to_decimal(duck):
    text = _duck(duck, "SELECT CAST(note AS DECIMAL(18,3)) FROM users")
    assert PLANTED not in text


def test_duckdb_bare_number_and_contraction(duck):
    text = _duck(duck, "SELECT CAST(big AS SMALLINT) FROM users")
    assert NUMBER not in text
    # The message isn't cut at its own "can't", and the types stay.
    assert "can't be cast" in text and "INT64" in text and "INT16" in text


def test_duckdb_overflow_numbers(duck):
    text = _duck(duck, "SELECT big * big * big FROM users")
    assert NUMBER not in text and "Overflow in multiplication of INT64" in text


def test_duckdb_error_function_text_is_not_shown(duck):
    for sql in ("SELECT error(note) FROM users",
                "SELECT error('plain words ' || id) FROM users",
                f"SELECT error('Division by zero {PLANTED}')"):
        text = _duck(duck, sql)
        assert PLANTED not in text and "plain words" not in text
        assert text.startswith("InvalidInputException: Invalid Input Error")


def test_duckdb_value_on_a_later_line(duck):
    text = _duck(duck, "SELECT strptime(d, '%Y-%m-%d') FROM users")
    assert PLANTED not in text and "2024-13-45" not in text


def test_duckdb_json_input_echo(duck):
    for sql in ("SELECT json_extract(note, '$.a') FROM users",
                "SELECT note::JSON FROM users"):
        assert PLANTED not in _duck(duck, sql)


def test_duckdb_value_as_a_regex(duck):
    duck.execute("CREATE TABLE r (p VARCHAR)")
    duck.execute("INSERT INTO r VALUES (?)", [f"({PLANTED}"])
    assert PLANTED not in _duck(duck, "SELECT regexp_matches('x', p) FROM r")


def test_duckdb_constraint_error(duck):
    duck.execute("CREATE TABLE k (v VARCHAR PRIMARY KEY)")
    duck.execute("INSERT INTO k VALUES (?)", [QUOTED_VALUE])
    exc = _raised(lambda: duck.execute("INSERT INTO k VALUES (?)", [QUOTED_VALUE]))
    assert PLANTED not in errors.scrub(exc)


# -- DuckDB: the message stays useful ----------------------------------------------

@pytest.mark.parametrize("sql,kept", [
    ("SELECT custid FROM users",
     'Binder Error: Referenced column "custid" not found in FROM clause'),
    ("SELECT * FROM odrers", "Catalog Error: Table with name odrers does not exist"),
    ("SELEC 1", 'Parser Error: syntax error at or near "SELEC"'),
    ("SELECT 1 // 0", "Division by zero"),
    ("SELECT nosuchfn(id) FROM users",
     "Catalog Error: Scalar Function with name nosuchfn does not exist"),
    ("SELECT u.id FROM users u, users v WHERE id = 1",
     'Ambiguous reference to column name "id"'),
    ("SELECT id FROM users GROUP BY note",
     'column "id" must appear in the GROUP BY clause'),
    ("SELECT lower(id) FROM users",
     "No function matches the given name and argument types 'lower(INTEGER)'"),
    ("SELECT CAST(note AS DECIMAL(18,3)) FROM users", "DECIMAL(18,3)"),
    ("SELECT CAST(big AS INT) FROM users", "out of range for the destination type INT32"),
])
def test_duckdb_messages_keep_names_and_kind(duck, sql, kept):
    text = _duck(duck, sql)
    assert kept in text, text
    assert PLANTED not in text and NUMBER not in text and "LINE" not in text


def test_duckdb_name_not_in_the_query_is_not_kept(duck):
    # A quoted run is kept as a name only when the query itself wrote it.
    exc = _raised(lambda: duck.execute("SELECT custid FROM users").fetchall())
    assert "custid" not in errors.scrub(exc, sql="SELECT 1")
    assert "custid" not in errors.scrub(exc)


# -- SQLite --------------------------------------------------------------------------

@pytest.fixture
def lite():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE users (id INT, note TEXT, big INT)")
    con.execute("INSERT INTO users VALUES (1, ?, ?)",
                (QUOTED_VALUE, 9223372036854775807))
    yield con
    con.close()


def _lite(con, sql):
    return errors.scrub(_raised(lambda: con.execute(sql).fetchall()), sql=sql)


def test_sqlite_json_path_from_a_cell(lite):
    text = _lite(lite, "SELECT json_extract('{}', note) FROM users")
    assert PLANTED not in text and "bad JSON path" in text


# SQLite takes an expression as RAISE's message from 3.47.0 on; before, only
# a string literal.
RAISE_EXPRESSION = sqlite3.sqlite_version_info >= (3, 47, 0)


@pytest.mark.parametrize("message", [
    "'salary of alice is 250000'",
    pytest.param("'salary of alice is ' || NEW.v", marks=pytest.mark.skipif(
        not RAISE_EXPRESSION,
        reason="RAISE takes only a string literal before SQLite 3.47.0")),
])
def test_sqlite_trigger_raise_text_is_not_shown(lite, message):
    lite.execute("CREATE TABLE log (v TEXT)")
    lite.execute("CREATE TRIGGER t BEFORE INSERT ON log BEGIN "
                 f"SELECT RAISE(ABORT, {message}); END")
    exc = _raised(lambda: lite.execute("INSERT INTO log VALUES ('250000')"))
    text = errors.scrub(exc)
    assert "250000" not in text and "alice" not in text
    assert "RAISE" in text


@pytest.mark.parametrize("sql,kept", [
    ("SELECT custid FROM users", "no such column: custid"),
    ("SELECT * FROM odrers", "no such table: odrers"),
    ("SELEC 1", 'near "SELEC": syntax error'),
    ("SELECT nosuchfn(id) FROM users", "no such function: nosuchfn"),
    ("SELECT id FROM users u, users v", "ambiguous column name: id"),
    ("SELECT sum(big) FROM (SELECT big FROM users UNION ALL SELECT big FROM users)",
     "integer overflow"),
    ("SELECT * FROM users WHERE id IN (SELECT id, note FROM users)",
     "sub-select returns 2 columns - expected 1"),
    ("SELECT lower() FROM users", "wrong number of arguments to function lower()"),
    ("SELECT count(*) FROM users GROUP BY sum(id)",
     "aggregate functions are not allowed in the GROUP BY clause"),
    ("SELECT json(note) FROM users", "malformed JSON"),
])
def test_sqlite_messages_keep_names_and_kind(lite, sql, kept):
    text = _lite(lite, sql)
    assert kept in text, text
    assert text.startswith("OperationalError [SQLITE_ERROR]")
    assert PLANTED not in text


# -- Postgres shapes (psycopg: message, sqlstate and diag) --------------------------

class _Diag:
    def __init__(self, primary, context=None):
        self.message_primary = primary
        self.context = context


class _PgError(Exception):
    """Stands in for a psycopg error: str() is the primary message plus
    DETAIL/HINT/CONTEXT/LINE lines; `sqlstate` and `diag` as psycopg has
    them (`primary`: the primary message, by default the first line)."""

    def __init__(self, message, sqlstate, context=None, primary=None):
        super().__init__(message)
        self.sqlstate = sqlstate
        self.diag = _Diag(message.split("\n")[0] if primary is None else primary,
                          context)


class _PgErrorNoDiag(Exception):
    """A Postgres-shaped error with only str() and `sqlstate`."""

    def __init__(self, message, sqlstate):
        super().__init__(message)
        self.sqlstate = sqlstate


PG_VALUES = [
    # Two quotes inside the value.
    (f'invalid input syntax for type integer: "x" {PLANTED} "y"\n'
     f"LINE 1: SELECT note::int FROM users", "22P02", None),
    (f'value "{NUMBER}" is out of range for type integer', "22003", None),
    (f'invalid input syntax for type date: "2024" {PLANTED} "x"', "22007", None),
    (f'malformed array literal: "{{" {PLANTED} "}}"', "22P02", None),
    (f"invalid input value for enum mood: «a» {PLANTED} «b»", "22P02", None),
    # RAISE EXCEPTION from a view, function or trigger: any words at all.
    (f"user alert: alice_salary_is_250000 {PLANTED}", "P0001",
     "PL/pgSQL function f() line 3 at RAISE"),
    (f"{PLANTED} no rows", "P0002", None),
    (f"assertion failed {PLANTED}", "P0004", None),
    # RAISE with a borrowed SQLSTATE: only the context tells.
    (f"division by zero for {PLANTED}", "22012",
     "PL/pgSQL function g(integer) line 4 at RAISE\nSQL statement \"SELECT g(1)\""),
    (f'column "custid" does not exist {PLANTED}', "42703",
     "PL/pgSQL function h() line 2 at RAISE"),
    (f"plpy says {PLANTED}", "XX000", "PL/Python function \"p\""),
]


@pytest.mark.parametrize("message,sqlstate,context", PG_VALUES)
def test_postgres_values_never_survive(message, sqlstate, context):
    exc = _PgError(message, sqlstate, context)
    text = errors.scrub(exc, sql="SELECT custid, note FROM users")
    assert PLANTED not in text and NUMBER not in text and "alice" not in text
    assert "250000" not in text
    assert text.startswith(f"_PgError [{sqlstate}]")


def test_postgres_raise_says_why_its_text_is_hidden():
    text = errors.scrub(_PgError("salary 250000", "P0001",
                                 "PL/pgSQL function f() line 3 at RAISE"))
    assert text == ("_PgError [P0001]: a function or trigger raised an error "
                    "(RAISE EXCEPTION); its text isn't shown because it can "
                    "hold data values")


PG_USEFUL = [
    ('column "custid" does not exist\nLINE 1: SELECT custid FROM shop.users\n'
     "               ^", "42703", 'column "custid" does not exist'),
    ("column o.custid does not exist", "42703", "column o.custid does not exist"),
    ('relation "shop.odrers" does not exist\nLINE 1: SELECT * FROM shop.odrers',
     "42P01", 'relation "shop.odrers" does not exist'),
    ('syntax error at or near "SELEC"\nLINE 1: SELEC 1', "42601",
     'syntax error at or near "SELEC"'),
    ("division by zero", "22012", "division by zero"),
    ("permission denied for table orders", "42501",
     "permission denied for table orders"),
    ("value too long for type character varying(5)", "22001",
     "value too long for type character varying(5)"),
    ('column reference "id" is ambiguous\nLINE 1: SELECT id FROM', "42702",
     'column reference "id" is ambiguous'),
    ('column "u.note" must appear in the GROUP BY clause or be used in an '
     "aggregate function", "42803",
     'column "u.note" must appear in the GROUP BY clause or be used in an '
     "aggregate function"),
    ("function lower(integer) does not exist\nHINT:  No function matches",
     "42883", "function lower(integer) does not exist"),
    ("operator does not exist: text = integer\nHINT:  No operator", "42883",
     "operator does not exist: text = integer"),
    ('missing FROM-clause entry for table "o"', "42P01",
     'missing FROM-clause entry for table "o"'),
    ('invalid input syntax for type integer: "abc"', "22P02",
     "invalid input syntax for type integer: (…)"),
    ("integer out of range", "22003", "integer out of range"),
]


@pytest.mark.parametrize("message,sqlstate,kept", PG_USEFUL)
def test_postgres_messages_keep_names_and_kind(message, sqlstate, kept):
    sql = ("SELEC custid, o.custid, id, u.note FROM shop.users u, shop.odrers, o, "
           "shop.orders WHERE lower(id) = 1")
    text = errors.scrub(_PgError(message, sqlstate), sql=sql)
    assert text == f"_PgError [{sqlstate}]: {kept}"


def test_postgres_quoted_name_kept_only_when_the_query_wrote_it():
    exc = _PgError('column "alice_at_example" does not exist', "42703")
    assert "alice_at_example" not in errors.scrub(exc, sql="SELECT 1")
    # A word inside a string literal of the query isn't a name it wrote.
    assert "alice_at_example" not in errors.scrub(
        exc, sql="SELECT * FROM t WHERE x = 'alice_at_example'")
    assert "alice_at_example" in errors.scrub(
        exc, sql="SELECT alice_at_example FROM t")


def test_postgres_template_with_extra_words_is_scrubbed():
    # A message that only starts like a template doesn't keep its quotes.
    exc = _PgError(f'column "custid" does not exist "{PLANTED}" x', "42703")
    assert PLANTED not in errors.scrub(exc, sql="SELECT custid")


# -- the random test -------------------------------------------------------------------

PIECES = ["'", '"', "''", '""', "`", "``", "\\", "\\'", '\\"', "\n", "\r\n", "«",
          "»", " ", "x", "7", "é", "日本", "\U0001f600", "can't", "it's ",
          "LINE 1:", "DETAIL:", "Key (", ")", "(", "!", ".", ",", "$", "%"]


def _planted(rng: random.Random) -> tuple[str, str]:
    letters = "BCDFGHJKLMNPQRSTVWXZ"
    marker = "MK" + "".join(rng.choice(letters) for _ in range(8))
    left = "".join(rng.choice(PIECES) for _ in range(rng.randint(0, 4)))
    right = "".join(rng.choice(PIECES) for _ in range(rng.randint(0, 4)))
    return left + marker + right, marker


DUCK_PROBES = [
    "SELECT CAST(v AS INTEGER) FROM t", "SELECT CAST(v AS DATE) FROM t",
    "SELECT CAST(v AS DECIMAL(18,3)) FROM t", "SELECT v::JSON FROM t",
    "SELECT json_extract(v, '$.a') FROM t", "SELECT strptime(v, '%Y-%m-%d') FROM t",
    "SELECT error(v) FROM t", "SELECT regexp_matches('x', v) FROM t",
    "SELECT CAST(v AS UUID) FROM t", "SELECT CAST(v AS BOOLEAN) FROM t",
    "SELECT CAST(v AS TIMESTAMP) FROM t", "SELECT CAST(v AS INTERVAL) FROM t",
    "SELECT CAST(v AS mood) FROM t", "SELECT CAST(v AS INTEGER[]) FROM t",
]
LITE_PROBES = [
    "SELECT json_extract('{}', v) FROM t", "SELECT json_extract('{}', '$.' || v) FROM t",
    "SELECT * FROM t, json_each(t.v)", "SELECT v -> '$' FROM t",
]


def test_random_planted_values_duckdb():
    duckdb = pytest.importorskip("duckdb")
    rng = random.Random(20261229)
    con = duckdb.connect(":memory:")
    con.execute("CREATE TYPE mood AS ENUM ('ok', 'sad')")
    errors_seen = 0
    for _ in range(150):
        value, marker = _planted(rng)
        con.execute("DROP TABLE IF EXISTS t")
        con.execute("CREATE TABLE t (v VARCHAR, k VARCHAR UNIQUE)")
        con.execute("INSERT INTO t VALUES (?, ?)", [value, value])
        for sql in DUCK_PROBES:
            try:
                con.execute(sql).fetchall()
                continue
            except Exception as exc:  # noqa: BLE001
                text = errors.scrub(exc, sql=sql)
            errors_seen += 1
            assert marker.lower() not in text.lower(), (sql, value, text)
        exc = _raised(lambda: con.execute("INSERT INTO t VALUES (?, ?)", [value, value]))
        assert marker.lower() not in errors.scrub(exc).lower(), (value, str(exc))
    assert errors_seen > 1000


def test_random_planted_numbers_duckdb():
    duckdb = pytest.importorskip("duckdb")
    rng = random.Random(1229)
    con = duckdb.connect(":memory:")
    for _ in range(100):
        n = rng.randint(10**9, 10**17) * rng.choice((1, -1))
        con.execute("DROP TABLE IF EXISTS t")
        con.execute("CREATE TABLE t (n BIGINT, f DOUBLE)")
        con.execute("INSERT INTO t VALUES (?, ?)", [n, n + 0.25])
        for sql in ("SELECT CAST(n AS SMALLINT) FROM t", "SELECT CAST(n AS INTEGER) FROM t",
                    "SELECT n * n * n FROM t", "SELECT CAST(n AS DECIMAL(4,1)) FROM t",
                    "SELECT CAST(f AS INTEGER) FROM t", "SELECT CAST(n AS UTINYINT) FROM t"):
            try:
                con.execute(sql).fetchall()
                continue
            except Exception as exc:  # noqa: BLE001
                text = errors.scrub(exc, sql=sql)
            assert str(abs(n)) not in text, (sql, text)
            assert str(abs(n))[:9] not in text, (sql, text)


def test_random_planted_values_sqlite():
    rng = random.Random(29122026)
    seen = 0
    for _ in range(200):
        value, marker = _planted(rng)
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE t (v TEXT)")
        con.execute("INSERT INTO t VALUES (?)", (value,))
        for sql in LITE_PROBES:
            try:
                con.execute(sql).fetchall()
                continue
            except Exception as exc:  # noqa: BLE001
                text = errors.scrub(exc, sql=sql)
            seen += 1
            assert marker.lower() not in text.lower(), (sql, value, text)
        # The value as RAISE's literal message on every SQLite; as an
        # expression only where SQLite takes one (3.47.0 on).
        literal = "'" + value.replace("'", "''") + "'"
        for message in [literal] + (["NEW.v"] if RAISE_EXPRESSION else []):
            con.execute("DROP TABLE IF EXISTS w")
            con.execute("CREATE TABLE w (v TEXT)")
            con.execute("CREATE TRIGGER tr BEFORE INSERT ON w BEGIN "
                        f"SELECT RAISE(ABORT, {message}); END")
            exc = _raised(lambda: con.execute("INSERT INTO w VALUES (?)", (value,)))
            assert marker.lower() not in errors.scrub(exc).lower(), (message, value)
        con.close()
    assert seen > 100


def test_random_planted_values_postgres_shapes():
    rng = random.Random(16)
    templates = [   # (primary message, what psycopg's str() adds, SQLSTATE)
        ('invalid input syntax for type integer: "{v}"', "\nLINE 1: SELECT v::int", "22P02"),
        ('invalid input syntax for type json: "{v}"',
         '\nDETAIL:  Token "{v}" is invalid.\nCONTEXT:  JSON data, line 1: {v}', "22P02"),
        ('date/time field value out of range: "{v}"', "", "22008"),
        ('invalid input value for enum mood: "{v}"', "\nLINE 1: SELECT", "22P02"),
        ('duplicate key value violates unique constraint "k"',
         "\nDETAIL:  Key (v)=({v}) already exists.", "23505"),
        ("{v}", "\nCONTEXT:  PL/pgSQL function f() line 3 at RAISE", "P0001"),
        ('value "{v}" is out of range for type integer', "", "22003"),
        ('new row for relation "t" violates check constraint "c"',
         "\nDETAIL:  Failing row contains ({v}).", "23514"),
    ]
    for _ in range(300):
        value, marker = _planted(rng)
        for primary, rest, code in templates:
            primary, rest = primary.format(v=value), rest.format(v=value)
            for exc in (_PgError(primary + rest, code, primary=primary),
                        _PgErrorNoDiag(primary + rest, code)):
                text = errors.scrub(exc, sql="SELECT v FROM t")
                assert marker.lower() not in text.lower(), (primary + rest, text)


# -- other places a database error becomes text ---------------------------------------

def test_verify_detail_and_reason_carry_no_value(duck, lite):
    from truequery import verify
    exc = _raised(lambda: duck.execute("SELECT CAST(note AS INTEGER) FROM users").fetchall())
    assert PLANTED not in verify.error_detail(exc) and PLANTED not in verify.error_text(exc)
    assert verify.error_detail(exc).startswith("ConversionException")
    exc = _raised(lambda: lite.execute("SELECT json_extract('{}', note) FROM users").fetchall())
    assert PLANTED not in verify.error_detail(exc) and PLANTED not in verify.error_text(exc)
    assert "bad JSON path" in verify.error_text(exc)


def test_mcp_internal_error_carries_no_value(tmp_path):
    from truequery import mcp_server
    srv = mcp_server.MCPServer(root=str(tmp_path))
    res = srv._crash_result("truequery_verify_query",
                            RuntimeError(f"boom: {QUOTED_VALUE}"))
    text = res["content"][0]["text"]
    assert PLANTED not in text and text.startswith(
        "internal error running truequery_verify_query: RuntimeError")


def test_bytes_of_a_value_go_too():
    text = errors.scrub(_PgError('invalid byte sequence for encoding "UTF8": 0xc3 0x28',
                                 "22021"))
    assert "0xc3" not in text and "0x28" not in text
    assert text.startswith("_PgError [22021]: invalid byte sequence for encoding")
