"""`errors.scrub`: what is left of a message keeps only the databases' own
words, the names the query wrote, type names and punctuation; a quote
without its partner drops everything from the first quote; DuckDB's JSON
messages keep their fixed start; Postgres messages that print a function
or a type keep it only when the query wrote it.

Real DuckDB errors; Postgres shapes as psycopg reports them."""

from __future__ import annotations

import pytest

from truequery.adapters import errors

from test_error_scrub_every_db import _PgError, _raised

EMAIL = "alice.smith@example.com"
PARTS = ("alice", "smith", "example")


def _clean(text):
    low = text.lower()
    assert not [p for p in PARTS if p in low], text
    return text


@pytest.fixture
def duck():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE users (id INT, email VARCHAR)")
    con.execute("INSERT INTO users VALUES (1, ?)", [EMAIL])
    yield con
    con.close()


def _duck(con, sql):
    return errors.scrub(_raised(lambda: con.execute(sql).fetchall()), sql=sql)


# -- DuckDB's JSON messages ----------------------------------------------------------

JSON_TARGETS = ("INT", "INT[]", "DOUBLE", "BOOLEAN", "STRUCT(a INT)",
                "MAP(VARCHAR, INT)", "DATE", "VARCHAR[]")


@pytest.mark.parametrize("target", JSON_TARGETS)
@pytest.mark.parametrize("pad", [0, 1, 20, 40, 45, 48, 50, 55, 60, 200])
@pytest.mark.parametrize("prefix", ["", '\\"', "x"])
def test_json_messages_keep_no_cell_text(duck, target, pad, prefix):
    for value in (f"""json_object('k', '{prefix}' || email || repeat('x', {pad}))""",
                  f"""json_array('{prefix}' || email || repeat('x', {pad}))""",
                  f"""to_json('{prefix}' || email || repeat('x', {pad}))"""):
        for sql in (f"SELECT {value}::JSON::{target} FROM users",
                    f"SELECT ({value}::JSON -> 'k')::{target} FROM users",
                    f"SELECT json_extract({value}::JSON, '$.k')::{target} FROM users"):
            try:
                duck.execute(sql).fetchall()
            except Exception:  # noqa: BLE001
                _clean(_duck(duck, sql))


def test_json_messages_keep_their_fixed_start(duck):
    text = _duck(duck, "SELECT json_object('k', email)::JSON::INT FROM users")
    assert text.startswith("ConversionException: Conversion Error: "), text
    assert text.endswith("(…)"), text
    text = _duck(duck, "SELECT email::JSON FROM users")
    assert "Malformed JSON at byte" in text and text.endswith("Input: (…)"), text


@pytest.mark.parametrize("message,said", [
    ('Conversion Error: Failed to cast value to numerical: {"k":"alice"}',
     "Conversion Error: Failed to cast value to numerical: (…)"),
    ('Conversion Error: Expected ARRAY, but got OBJECT: {"k":"alice.smi...',
     "Conversion Error: Expected ARRAY, but got OBJECT: (…)"),
    ('Conversion Error: Object {"k":"alice"} has unknown key "alice"',
     "Conversion Error: Object (…) has unknown key (…)"),
    ("Conversion Error: Malformed JSON at byte 0 of input: unexpected character.  "
     'Input: "alice" when casting from source column note',
     "Conversion Error: Malformed JSON at byte … of input: unexpected "
     "character. Input: (…)"),
])
def test_json_message_shapes(message, said):
    assert errors.scrub_text(message, sql="SELECT note::JSON FROM t") == said


# -- a quote without its partner -----------------------------------------------------

@pytest.mark.parametrize("message", [
    'Conversion Error: cast failed: {"k":"alice.smith@example.comxx...',
    'Conversion Error: cast failed: "a" then "alice smith',
    "Conversion Error: cast failed: 'it' 'alice smith",
    'Conversion Error: cast failed: "a\\" alice smith',
    "Conversion Error: cast failed: «a» «alice smith",
])
def test_a_quote_without_its_partner_drops_the_rest(message):
    text = _clean(errors.scrub_text(message, sql="SELECT 1"))
    assert text in ("Conversion Error: cast failed: (…)",
                    "Conversion Error: cast failed: {(…)"), text


@pytest.mark.parametrize("message,said", [
    ('Conversion Error: a "x\\"y" b', "Conversion Error: a (…) b"),
    ('Conversion Error: a "x" b "y" c', "Conversion Error: a (…) c"),
    ("Conversion Error: can't cast 'x' to INT", "Conversion Error: can't cast (…) to INT"),
])
def test_balanced_quotes_keep_the_words_around(message, said):
    assert errors.scrub_text(message, sql="SELECT 1") == said


def test_the_quote_count_takes_time_in_line_with_the_length():
    import time
    text = "Conversion Error: " + "\\" * 200_000 + '"x"'
    start = time.monotonic()
    errors.scrub_text(text)
    assert time.monotonic() - start < 2


# -- Postgres messages that print a function or a type ---------------------------------

SQL = "SELECT lower(id), my_agg(id), shop.f(id) FROM shop.notes"


@pytest.mark.parametrize("message,said", [
    (f"function {EMAIL}() does not exist", "function (…) does not exist"),
    ("function alice() does not exist", "function (…) does not exist"),
    (f"aggregate {EMAIL}(integer) does not exist", "aggregate (…) does not exist"),
    (f"procedure {EMAIL}() does not exist", "procedure (…) does not exist"),
    (f"routine {EMAIL} does not exist", "routine (…) does not exist"),
    (f"function {EMAIL} is not unique", "function (…) is not unique"),
    (f"{EMAIL}() is not a procedure", "(…) is not a procedure"),
    (f"function {EMAIL}(integer) is not an aggregate",
     "function (…) is not an aggregate"),
    (f"{EMAIL}(integer) is not an aggregate function",
     "(…) is not an aggregate function"),
    (f"{EMAIL}(integer) is an aggregate function", "(…) is an aggregate function"),
    (f"cast from type {EMAIL} to type integer does not exist",
     "cast from type (…) does not exist"),
    ("function lower(integer) does not exist", "function lower(integer) does not exist"),
    ("function lower(integer, text) does not exist",
     "function lower(integer, text) does not exist"),
    ("function shop.f(character varying) is not unique",
     "function shop.f(character varying) is not unique"),
    ("my_agg(integer) is not a procedure", "my_agg(integer) is not a procedure"),
    ("cast from type integer to type date does not exist",
     "cast from type integer to type date does not exist"),
])
def test_signature_messages(message, said):
    assert errors.scrub(_PgError(message, "42883"), sql=SQL) == \
        f"_PgError [42883]: {said}"


@pytest.mark.parametrize("head", ["function ", "aggregate ", "procedure ", "routine ",
                                  "cast from type "])
def test_a_long_signature_message_shows_its_head_only(head):
    message = head + EMAIL + "x" * 20_000 + "() does not exist"
    text = errors.scrub(_PgError(message, "42883"), sql=SQL)
    _clean(text)
    assert text == f"_PgError [42883]: {head}(…)", text


# -- words the messages don't use ------------------------------------------------------

@pytest.mark.parametrize("message,said", [
    ("bad value alice smith here", "bad value (…) here"),
    ("Invalid Input Error: alice smith", "Invalid Input Error: (…)"),
    ("Conversion Error: zebra-quartz7 x", "Conversion Error: (…) x"),
    ("alice smith", "(…)"),
])
def test_unknown_words_become_one_placeholder(message, said):
    assert errors.scrub_text(message, sql="SELECT 1") == said


def test_names_the_query_wrote_stay():
    text = errors.scrub_text("Binder Error: Referenced column custid not found",
                             sql="SELECT custid FROM orders")
    assert text == "Binder Error: Referenced column custid not found"
    text = errors.scrub_text("Binder Error: Referenced column custid not found",
                             sql="SELECT 1")
    assert text == "Binder Error: Referenced column (…) not found"


def test_common_os_and_sqlite_words_stay():
    assert errors.scrub_text("datatype mismatch") == "datatype mismatch"
    assert errors.scrub_text("No such file or directory") == "No such file or directory"


def test_type_sizes_stay():
    assert errors.scrub_text("value too long for type character varying(5)") == \
        "value too long for type character varying(5)"
    assert errors.scrub_text("Could not convert to DECIMAL(18,3)") == \
        "Could not convert to DECIMAL(18,3)"


@pytest.mark.parametrize("message", [
    "Binder Error: Referenced column alice not found",
    "Catalog Error: Table with name smith does not exist",
    "Parser Error: syntax error at or near alice",
    "Invalid Input Error: alice.smith@example.com",
    "Out of Range Error: alice",
])
def test_the_word_filter_alone_keeps_no_planted_word(message):
    _clean(errors.scrub_text(message, sql="SELECT custid FROM orders"))


def test_mysql_messages_go_through_the_same_words():
    class Err(Exception):
        pass
    Err.__module__ = "pymysql.err"
    exc = Err(1305, "FUNCTION shop.alice does not exist")
    assert errors.scrub(exc, sql="SELECT 1") == \
        "Err [1305]: FUNCTION (…) does not exist"
    assert errors.scrub(exc, sql="SELECT shop.alice(1)") == \
        "Err [1305]: FUNCTION shop.alice does not exist"

