"""Postgres errors carry no cell value, against a real Postgres
(TRUEQUERY_TEST_PG_DSN; skipped without it): a value holding quotes, a
number out of range, RAISE EXCEPTION from a function a view calls, with
its own SQLSTATE or a borrowed one, and messages without quotes. The names
the query wrote stay."""

from __future__ import annotations

import pytest

import pg_shop
from truequery.adapters import errors, sql_gate

PLANTED = "PLANTEDWORDALICE"
# Cells shaped like names.
NAME_LIKE = ["alice.smith@example.com", "sk_" "live_51HxQ2abcDEF",
             "bob.smith.example.com", "carol.dana.example.org.uk",
             "erin.frank@example.com(integer,integer)", "gina(integer)",
             "https://intra.example/x?id=hank"]
SECRET_PARTS = ("alice", "smith", "sk_live", "51HxQ2", "dana", "erin", "frank",
                "gina", "intra", "hank")
REG_TYPES = ("regclass", "regproc", "regprocedure", "regoper", "regoperator",
             "regtype", "regnamespace", "regrole", "regcollation", "regconfig",
             "regdictionary")


@pytest.fixture(scope="module")
def shop():
    s = pg_shop.Shop()
    ro = s.role["ro"]
    s.run_admin([
        "CREATE TABLE shop.notes (id int, note text, big bigint);",
        f"INSERT INTO shop.notes VALUES (1, $$x\" {PLANTED} \"y$$, 987654321098);",
        "CREATE FUNCTION shop.alarm(t text) RETURNS int LANGUAGE plpgsql AS "
        "$f$BEGIN RAISE EXCEPTION 'alert for %', t; END$f$;",
        "CREATE FUNCTION shop.alarm2(t text) RETURNS int LANGUAGE plpgsql AS "
        "$f$BEGIN RAISE EXCEPTION USING ERRCODE = '22012', "
        "MESSAGE = 'division by zero ' || t; END$f$;",
        "CREATE FUNCTION shop.check_it(t text) RETURNS int LANGUAGE plpgsql AS "
        "$f$BEGIN ASSERT t IS NULL, 'not null: ' || t; RETURN 1; END$f$;",
        "CREATE VIEW shop.alarms AS SELECT shop.alarm(note) AS a FROM shop.notes;",
        "CREATE VIEW shop.alarms2 AS SELECT shop.alarm2(note) AS a FROM shop.notes;",
        "CREATE VIEW shop.checks AS SELECT shop.check_it(note) AS a FROM shop.notes;",
        "CREATE TABLE shop.people (id int, v text);",
        "INSERT INTO shop.people VALUES " + ", ".join(
            f"({i}, $${v}$$)" for i, v in enumerate(NAME_LIKE)) + ";",
        f"GRANT SELECT ON shop.notes, shop.alarms, shop.alarms2, shop.checks, "
        f"shop.people TO {ro};",
    ])
    yield s
    s.drop()


@pytest.fixture
def ro(shop):
    from truequery.adapters import postgres as PG
    a = PG.open_connection("shop_pg", {"kind": "postgres", "dsn_env": "TQ_DSN"},
                           environ={"TQ_DSN": shop.dsn("ro")})
    yield a
    a.close()


def _failed(adapter, sql):
    # The read-only check must let it through, or the server never sees it.
    gate = sql_gate.check_readonly(sql, "postgres")
    assert gate.ok, (sql, gate.reason)
    with pytest.raises(errors.QueryFailed) as info:
        adapter.execute_readonly(sql)
    return str(info.value), info.value.code


@pytest.mark.parametrize("sql,code", [
    ("SELECT note::int FROM shop.notes", "22P02"),
    ("SELECT note::date FROM shop.notes", "22007"),
    ("SELECT note::json FROM shop.notes", "22P02"),
    ("SELECT big::int FROM shop.notes", "22003"),
    ("SELECT (big::text || 'x')::int FROM shop.notes", "22003"),
    ("SELECT ('{' || note || '}')::int[] FROM shop.notes", "22P02"),
])
def test_values_never_survive(ro, sql, code):
    text, got = _failed(ro, sql)
    assert got == code and f"[{code}]" in text
    assert PLANTED not in text and "987654321098" not in text


@pytest.mark.parametrize("view,code", [("shop.alarms", "P0001"),
                                       ("shop.alarms2", "22012"),
                                       ("shop.checks", "P0004")])
def test_raise_from_a_view_is_never_shown(ro, view, code):
    text, got = _failed(ro, f"SELECT * FROM {view}")
    assert got == code
    assert PLANTED not in text and "alert" not in text and "not null" not in text
    assert text.endswith(errors.PG_USER_TEXT)


@pytest.mark.parametrize("sql,kept", [
    ("SELECT custid FROM shop.notes", 'column "custid" does not exist'),
    ("SELECT n.custid FROM shop.notes n", "column n.custid does not exist"),
    ("SELECT * FROM shop.odrers", 'relation "shop.odrers" does not exist'),
    ("SELECT 1 FROM shop.notes WHERE id IN (SELECT id, note FROM shop.notes)",
     "subquery has too many columns"),
    ("SELECT 1 / 0", "division by zero"),
    ("SELECT lower(id) FROM shop.notes", "function lower(integer) does not exist"),
    ("SELECT note = 1 FROM shop.notes", "operator does not exist: text = integer"),
    ("SELECT id, note FROM shop.notes GROUP BY id",
     'column "notes.note" must appear in the GROUP BY clause'),
])
def test_names_and_kind_stay(ro, sql, kept):
    text, _ = _failed(ro, sql)
    assert kept in text, text


@pytest.mark.parametrize("reg", REG_TYPES)
def test_lookup_messages_keep_no_cell_text(ro, reg):
    for i in range(len(NAME_LIKE)):
        with pytest.raises(errors.QueryFailed) as info:
            ro.execute_readonly(f"SELECT v::{reg} FROM shop.people WHERE id = {i}")
        text = str(info.value)
        assert not [p for p in SECRET_PARTS if p.lower() in text.lower()], (
            reg, i, text)


def test_lookup_message_shapes(ro):
    # Either way only Postgres's own words stay.
    text, code = _failed(ro, "SELECT v::regoper FROM shop.people WHERE id = 0")
    assert code in ("42883", "3F000", "42601", "0A000"), text
    assert text.endswith(("operator does not exist: (…)", "schema (…) does not exist",
                          "(too many dotted names): (…)",
                          "cross-database references are not implemented: (…)")), text
    assert not [p for p in SECRET_PARTS if p.lower() in text.lower()], text


@pytest.mark.parametrize("call", [
    "has_function_privilege(v || '()', 'execute')",
    "pg_get_object_address('function', ARRAY[v], '{}')",
    "pg_get_object_address('aggregate', ARRAY[v], '{}')",
    "pg_get_object_address('procedure', ARRAY[v], '{}')",
    "pg_get_object_address('routine', ARRAY[v], '{}')",
])
def test_signature_messages_keep_no_cell_text(ro, call):
    # Refused by the read-only check, or the error keeps no cell text.
    for i in range(len(NAME_LIKE)):
        try:
            ro.execute_readonly(f"SELECT {call} FROM shop.people WHERE id = {i}")
            continue
        except errors.AdapterError as exc:
            text = str(exc)
        assert not [p for p in SECRET_PARTS if p.lower() in text.lower()], (
            call, i, text)


def test_signature_message_shape(ro):
    text, code = _failed(ro, "SELECT has_function_privilege('nosuchfn_q7()', "
                             "'execute')")
    assert code == "42883" and text.endswith("function (…) does not exist"), text
    # left() takes text: Postgres finds no left(integer, integer).
    text, code = _failed(ro, "SELECT left(id, id) FROM shop.notes")
    assert code == "42883", text
    assert text.endswith("function left(integer, integer) does not exist"), text


def test_the_fixture_server_speaks_english(ro):
    # Its messages are read for names; another language gets codes only.
    assert ro.english_messages is True


@pytest.mark.parametrize("sql,kept", [
    ("SELECT -note FROM shop.notes", "operator does not exist: - text"),
    ("SELECT note @> 1 FROM shop.notes", "operator does not exist: text @> integer"),
])
def test_postgres_own_operator_errors_stay(ro, sql, kept):
    text, _ = _failed(ro, sql)
    assert kept in text, text
