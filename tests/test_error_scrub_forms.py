"""`errors.scrub`: the parts of a message kept around a wiped value hold
no value, a message cut for length is never kept more fully than the same
message uncut, and a Postgres server that speaks another language gets
the error code only.

Real DuckDB errors; Postgres shapes as psycopg reports them, and a
stand-in psycopg for the server's language."""

from __future__ import annotations

import pytest

from truequery.adapters import errors

from test_error_scrub_every_db import _PgError, _PgErrorNoDiag, _raised

EMAIL = "alice.smith@example.com"
PARTS = ("alice", "smith", "example")


def _clean(text):
    low = text.lower()
    assert not [p for p in PARTS + ("4155550123",) if p in low], text
    return text


@pytest.fixture
def duck():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TYPE mood AS ENUM ('ok', 'sad')")
    con.execute("CREATE TABLE users (id INT, email VARCHAR, cust_id INT, "
                "phone VARCHAR, handle VARCHAR)")
    con.execute("INSERT INTO users VALUES (1, ?, 2, '4155550123', 'alice_smith')",
                [EMAIL])
    con.execute("CREATE TABLE orders (id INT, cust_id INT)")
    yield con
    con.close()


def _duck(con, sql):
    return errors.scrub(_raised(lambda: con.execute(sql).fetchall()), sql=sql)


# -- failing queries -------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    """WITH w AS (SELECT '''' || email || ' to ENUM(' AS "c)" FROM users) """
    """SELECT CAST("c)" AS INT) FROM w""",
    """WITH w AS (SELECT email || ' to ENUM(' AS "c)" FROM users) """
    """SELECT CAST("c)" AS mood) FROM w""",
    """WITH w AS (SELECT ''' to ENUM(' || email AS "x)" FROM users) """
    """SELECT CAST("x)" AS mood) FROM w""",
    "SELECT CAST(email AS mood) FROM users",
    "SELECT * FROM ordrs, (SELECT email FROM users) u",
    "SELECT custid FROM (SELECT email AS cust_id FROM users) w",
    "SELECT w.custid FROM (SELECT email AS cust_id FROM users) w",
    """WITH "x" AS (SELECT email FROM users) SELECT y.v FROM x""",
    "SELECT regexp_matches(email, 'x', email) FROM users",
    "SELECT nextval(email) FROM users",
    "SELECT error('CSV Error on Line: ' || phone) FROM users",
    """SELECT error('Binder Error: The "' || handle || '" argument in function """
    """"f" must be a constant expression') FROM users""",
    "SELECT CAST(email || chr(10) || chr(10) || 'LINE 1: x' || chr(10) || ' ^' "
    "AS INT) FROM users",
    "SELECT CAST('can' || chr(39) || 't' || email || chr(39) || 's' AS INT) FROM users",
    "SELECT handl FROM (PIVOT users ON handle USING count(*))",
    "SELECT zzz FROM (PIVOT users ON handle USING count(*))",
    "SELECT zzz FROM users PIVOT (count(*) FOR handle IN ('alice_smith'))",
])
def test_failing_queries_keep_no_cell_value(duck, sql):
    _clean(_duck(duck, sql))


def test_the_enum_message_still_reads_well(duck):
    text = _duck(duck, "SELECT CAST(email AS mood) FROM users")
    assert text == ("ConversionException: Conversion Error: Could not convert "
                    "string (…) to ENUM when casting from source column email")


def test_suggestions_stay_without_a_pivot(duck):
    text = _duck(duck, "SELECT custid FROM (SELECT email AS cust_id FROM users) w")
    assert text.endswith('Candidate bindings: "cust_id"')
    text = _duck(duck, "SELECT * FROM userz")
    assert text.endswith('Did you mean "users"?')


def test_a_catalog_name_the_query_never_wrote_is_wiped():
    for exc_text in (f"Catalog Error: Sequence with name {EMAIL} does not exist!",
                     "Catalog Error: Table with name alice_smith does not exist!"):
        text = errors.scrub_text(exc_text, sql="SELECT 1")
        assert text == "Catalog Error: " + exc_text.split(": ")[1].split(" with")[0] \
            + " with name (…) does not exist"
    long_ = errors.scrub_text("Catalog Error: Table with name " + EMAIL + "q" * 20_000)
    assert long_ == "Catalog Error: Table with name (…)"


def test_a_login_trigger_in_another_language_is_said_in_fixed_words():
    exc = _PgErrorNoDiag(f"Verbindung fehlgeschlagen: FEHLER:  {EMAIL}\n"
                         "ZUSAMMENHANG:  PL/pgSQL-Funktion f() Zeile 3 bei RAISE", None)
    assert errors.scrub(exc, connecting=True) == \
        f"_PgErrorNoDiag: {errors.PG_USER_TEXT}"


def test_a_csv_line_number_never_carries_a_value(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    bad = tmp_path / "bad.csv"
    bad.write_text(f'a,b\n1,2\n"CSV Error on Line: 9 {EMAIL},4\n', encoding="utf-8")
    con = duckdb.connect(":memory:")
    sql = f"SELECT * FROM read_csv('{bad}', header=true, columns={{'a':'INT','b':'INT'}})"
    text = _clean(errors.scrub(_raised(lambda: con.execute(sql).fetchall())))
    assert "CSV Error on Line: 3" in text and "9" not in text.replace("Line: 3", "")
    # error() can write the Invalid Input form: no number from it.
    forged = errors.scrub(_raised(lambda: con.execute(
        "SELECT error('CSV Error on Line: 4155550123')").fetchall()))
    assert "4155550123" not in forged and "CSV Error" in forged

    class InvalidInputException(Exception):
        pass
    InvalidInputException.__module__ = "duckdb"
    for first in (f"CSV Error on Line: 7{EMAIL}", f"CSV Error on Line: 7 {EMAIL}",
                  f"CSV Error on Line: {EMAIL}"):
        _clean(errors.scrub(InvalidInputException(f"Invalid Input Error: {first}\nx")))


@pytest.mark.parametrize("message", [
    'invalid byte sequence for encoding "ALICE": 0xc3 0x28',
    'invalid byte sequence for encoding "SMITH_EXAMPLE": 0xc3',
    'character with byte sequence 0xe2 in encoding "ALICE" has no equivalent '
    'in encoding "UTF8"',
])
def test_an_encoding_name_is_one_postgres_has(message):
    text = errors.scrub(_PgError(message, "22021"))
    _clean(text)
    assert "(…)" in text


# -- a message cut for length -----------------------------------------------------------

@pytest.mark.parametrize("message,said", [
    ("operator does not exist: " + EMAIL + "x" * 20_000,
     "operator does not exist: (…)"),
    ("more than one operator named " + EMAIL + "y" * 20_000,
     "more than one operator named (…)"),
    ("improper qualified name (too many dotted names): " + EMAIL + "."
     + ".".join(f"p{i}" for i in range(6_000)),
     "improper qualified name (too many dotted names): (…)"),
    ("improper qualified name (too many dotted names): " + EMAIL + "."
     + ".".join(f"p{i}" for i in range(200)),
     "improper qualified name (too many dotted names): (…)"),
    ("improper relation name (too many dotted names): " + EMAIL + "."
     + ".".join(["c"] * 6_000), "improper relation name (too many dotted names): (…)"),
    ("operator does not exist: text " + "= " * 8_000 + "integer",
     "operator does not exist: (…)"),
])
def test_a_long_bare_input_is_never_shown(message, said):
    for exc in (_PgError(message, "42883"), _PgErrorNoDiag(message, "42883")):
        text = errors.scrub(exc, sql="SELECT v::regoper, p1, c FROM t")
        assert text.endswith(": " + said), text[:200]
        _clean(text)


def test_a_cut_message_is_never_kept_more_fully_than_uncut():
    # The same start of a message, short and long: the long one shows at
    # most what the short one shows.
    for head in ("operator does not exist: ", "cross-database references are not "
                 "implemented: ", "improper relation name (too many dotted names): ",
                 "more than one operator named "):
        short = errors.scrub_text(head + EMAIL)
        long_ = errors.scrub_text(head + EMAIL + "z" * 20_000)
        assert long_.rstrip(" …") in short or len(long_) <= len(short), (short, long_)
        _clean(long_)


# -- other languages and quote characters ---------------------------------------------

@pytest.mark.parametrize("value,english", [
    ("C", True), ("POSIX", True), ("", True), ("C.UTF-8", True), ("C.utf8", True),
    ("en_US.UTF-8", True), ("en_GB", True), ("en", True),
    ("English_United States.1252", True),
    ("de_DE.UTF-8", False), ("es_ES.utf8", False), ("fr_FR", False), ("ja_JP.UTF-8", False),
    ("German_Germany.1252", False), ("eng", False), (None, False), ("Cx", False),
])
def test_which_server_languages_count_as_english(value, english):
    assert errors.english_messages(value) is english


@pytest.mark.parametrize("message,code", [
    (f"Operator existiert nicht: {EMAIL}", "42883"),
    (f"el operador no existe: {EMAIL}", "42883"),
    (f"l'opérateur n'existe pas : {EMAIL}", "42883"),
    (f"ungültige Eingabesyntax für Typ integer: »{EMAIL}«", "22P02"),
    (f"la colonne « {EMAIL} » n'existe pas", "42703"),
    ("division par zéro", "22012"),
])
def test_a_server_in_another_language_shows_the_code_only(message, code):
    for exc in (_PgError(message, code), _PgErrorNoDiag(message, code)):
        text = errors.scrub(exc, sql="SELECT v::regoper FROM t", english=False)
        assert text == f"{type(exc).__name__} [{code}]: {errors.OTHER_LANGUAGE_TEXT}"


@pytest.mark.parametrize("message", [
    f"invalid input syntax for type integer: „{EMAIL}”",
    f"invalid input syntax for type integer: 「{EMAIL}」",
    f"invalid input syntax for type integer: 『{EMAIL}』",
    f"invalid input syntax for type integer: ‹{EMAIL}›",
    f"invalid input syntax for type integer: “{EMAIL}”",
    f"invalid input syntax for type integer: ＂{EMAIL}＂",
    f"invalid input syntax for type integer: ‘{EMAIL}’ for x",
])
def test_quote_characters_beyond_ascii_count_as_quotes(message):
    for mysql in (False, True):
        _clean(errors.scrub_text(message, mysql=mysql))


def test_control_characters_never_reach_the_output():
    text = errors.scrub_text("Conversion Error: \x00\ue000\x1b[2J\x9b x")
    assert not [c for c in text if ord(c) < 32 or 0x7f <= ord(c) <= 0x9f], repr(text)


def test_contractions_still_read_well():
    text = errors.scrub_text("Type INT64 with value 5 can't be cast because it "
                             "doesn't fit")
    assert text == "Type INT64 with value … can't be cast because it doesn't fit"


class _FakeCursor:
    def __init__(self, con):
        self.con = con

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.con.sent.append(sql)
        if "lc_messages" in sql:
            self.rows = [(self.con.lc,)]
            return
        if sql.startswith("SELECT set_config"):
            return
        raise _PgError(f"Operator existiert nicht: {EMAIL}", "42883")

    def fetchall(self):
        return self.rows


class _FakeCon:
    def __init__(self, lc):
        self.lc, self.sent, self.read_only = lc, [], False

    def cursor(self):
        return _FakeCursor(self)

    def rollback(self):
        pass

    def close(self):
        pass


class _FakePsycopg:
    def __init__(self, lc):
        self.lc = lc

    def connect(self, conninfo, **kw):
        return _FakeCon(self.lc)


@pytest.mark.parametrize("lc,english", [("de_DE.UTF-8", False),
                                        ("en_US.UTF-8", True)])
def test_the_adapter_reads_the_server_language_on_connect(monkeypatch, lc, english):
    from truequery.adapters import postgres as PG
    monkeypatch.setattr(PG, "_import_psycopg", lambda: _FakePsycopg(lc))
    a = PG.PostgresAdapter("", connection_name="shop_pg")
    assert a.english_messages is english
    assert any("lc_messages" in sql for sql in a._con.sent)
    if english:
        return
    for run in (lambda: a.execute_readonly("SELECT v::regoper FROM t"),
                lambda: a._catalog("SELECT 1")):
        with pytest.raises(errors.QueryFailed) as info:
            run()
        assert str(info.value) == f"_PgError [42883]: {errors.OTHER_LANGUAGE_TEXT}"


# -- the suggestion rule reads the keyword ----------------------------------------------

def test_a_column_named_like_the_keyword_keeps_its_suggestions():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE t (pivot_date DATE, cust_id INT)")
    sql = "SELECT custid, pivot_date FROM t"
    text = errors.scrub(_raised(lambda: con.execute(sql).fetchall()), sql=sql)
    assert 'Candidate bindings: "cust_id"' in text, text
    con.close()
