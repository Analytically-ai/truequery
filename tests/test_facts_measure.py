"""`truequery init --from-db NAME --measure` on SQLite: what it finds, what
it must not call a link, where values may go, and a build that is stopped,
cut short or run twice. tests/test_mysql_facts.py runs the same shop on a
real MySQL."""

from __future__ import annotations

import _thread
import json
import os
import random
import sqlite3
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import facts_random as R
import facts_shop as S
import pytest
import yaml

from truequery import (adapters, cli, contract_v2, facts as F, fromdb, measure as M,
                       measurelinks as L, safewrite, settings)
from truequery.adapters import errors
from truequery.adapters.base import ColumnMeta, TableMeta
from truequery.adapters.sqlite import SQLiteAdapter

SRC = str(Path(__file__).resolve().parent.parent / "plugin" / "engine" / "src")


def target(path: Path) -> F.Target:
    ident = F._hash(["test", str(path)])
    return F.Target("sqlite", ident, ident, "main")


def build(path: Path, adapter=SQLiteAdapter, **kw) -> M.Result:
    return M.build(target(path), lambda: adapter(str(path), connection_name="x"), **kw)


def database(path: Path, *statements: str, **tables) -> Path:
    """`name=(columns, rows)`; columns as in CREATE TABLE."""
    con = sqlite3.connect(path)
    for sql in statements:
        con.execute(sql)
    for name, (cols, rows) in tables.items():
        con.execute(f"CREATE TABLE {name} ({cols})")
        if rows:
            con.executemany(f"INSERT INTO {name} VALUES "
                            f"({', '.join('?' * len(rows[0]))})", rows)
    con.commit()
    con.close()
    return path


def links(result) -> set[tuple]:
    return {(x["from"]["table"][5:], ",".join(x["from"]["columns"]),
             x["to"]["table"][5:], ",".join(x["to"]["columns"]))
            for x in result.doc["links"]}


def column(result, table, name):
    return result.doc["tables"][f"main.{table}"]["measured"]["columns"][name]


def keys(result, table):
    return result.doc["tables"][f"main.{table}"]["measured"]["keys"]


def timeless(doc: dict) -> dict:
    return json.loads(json.dumps(doc, sort_keys=True), object_hook=lambda d: {
        k: v for k, v in d.items() if k not in ("at", "started", "finished")})


@pytest.fixture(scope="module")
def shop_db(tmp_path_factory) -> Path:
    return S.sqlite(tmp_path_factory.mktemp("shop") / "shop.sqlite")


# -- what it finds -----------------------------------------------------------------

SHOP_LINKS = {
    ("orders", "customer_id", "customers", "id"),
    ("orders", "shop", "stores", "store_no"),            # only the values say so
    ("orders_archive", "customer_id", "customers", "id"),
    ("orders_archive", "shop", "stores", "store_no"),
    ("order_items", "order_id", "orders", "order_id"),
    ("order_items", "order_id", "orders_archive", "order_id"),   # half of them
    ("order_items", "product_id", "products", "id"),
    ("orders_archive", "order_id", "orders", "order_id"),        # some of them
    ("visits", "customer_id", "customers", "id"),
    ("invoices", "order_id", "orders", "order_id"),      # DECIMAL to INTEGER
    ("invoices", "order_id", "orders_archive", "order_id"),
    ("legacy_codes", "product_id", "products", "id"),
    ("staff", "manager_id", "staff", "staff_id"),
    ("calls", "territory_code", "visits", "territory_code"),     # no key at all
}


def check_shop(doc: dict, schema: str) -> None:
    """What both databases must say about the shop."""
    found = {(x["from"]["table"], ",".join(x["from"]["columns"]),
              x["to"]["table"], ",".join(x["to"]["columns"])): x for x in doc["links"]}
    at = len(schema) + 1
    assert {(a[at:], b, c[at:], d) for a, b, c, d in found} == SHOP_LINKS

    def link(a, b, c, d):
        return found[(f"{schema}.{a}", b, f"{schema}.{c}", d)]
    assert all(x["source"] == "measured" for x in found.values())
    by_values = link("orders", "shop", "stores", "store_no")
    assert by_values["why"] == ["values"] and by_values["chance"] < 0.1
    assert by_values["rows_per_value"] == {
        "from": {"mean": 25, "max": 25, "repeated": 1},
        "to": {"mean": 1, "max": 1, "repeated": 0}}
    half = link("order_items", "order_id", "orders_archive", "order_id")
    assert half["measured"]["share"] == 0.5 and half["measured"]["share_back"] == 1
    both = link("calls", "territory_code", "visits", "territory_code")
    assert both["kind"] == "no key"
    assert both["rows_per_value"]["from"]["repeated"] == 1
    assert both["rows_per_value"]["to"]["max"] == 223

    def table(name):
        return doc["tables"][f"{schema}.{name}"]

    def col(name, c):
        return table(name)["measured"]["columns"][c]
    assert table("orders")["measured"]["keys"] == [["order_id"]]
    assert ["order_id", "line"] in table("order_items")["measured"]["keys"]
    assert table("plans")["measured"]["keys"] == []      # six rows prove nothing
    assert table("visits")["measured"]["keys"] == []
    assert col("orders", "total") == {
        "nulls": 0, "distinct": 1000, "whole": False}
    assert col("orders", "order_date")["max"] == "2025-12-28"
    assert col("orders", "status")["nulls"] == 200
    assert col("invoices", "po_number") == {
        "nulls": 400, "distinct": 0, "max_length": 0, "digits": False,
        **({"personal": col("invoices", "po_number")["personal"]}
           if "personal" in col("invoices", "po_number") else {})}
    assert table("refunds")["measured"]["rows"] == 0
    assert table("refunds")["measured"]["columns"] == {}
    assert table("paid")["type"] == "view" and "measured" not in table("paid")
    odd = table("Odd `name\" 表")["measured"]
    assert odd["rows"] == 30 and odd["columns"]["total amount"]["distinct"] == 3
    assert odd["keys"][0] == ["select"]
    [copy] = doc["near_copies"]
    assert copy["tables"] == [f"{schema}.orders", f"{schema}.orders_archive"]
    assert copy["only_in"] == [["order_date"], ["placed_on"]]
    assert copy["rows"] == [1000, 500] and copy["score"] == 0.778
    assert copy["key"] == {"columns": ["order_id"], "share": [0.5, 1]}
    assert doc["not_checked"] == []
    assert "confirmed" not in json.dumps(doc)


def test_the_shop(shop_db):
    result = build(shop_db)
    check_shop(result.doc, "main")
    status = column(result, "orders", "status")
    assert status["values"] == ["PAID", "paid", S.LISTED[0], S.LISTED[1]]
    assert status["distinct"] == 4 and status["max_length"] == len(S.LISTED[0])
    assert column(result, "orders", "customer_id").keys() == {"nulls", "distinct", "whole"}
    memo = column(result, "invoices", "memo")
    assert memo["values"] == ["ok", S.LONG[:200]] and memo["values_cut"] == 1
    for table, name, why in (
            ("customers", "email", "by its name"),
            ("customers", "full_name", "by its name"),
            ("orders", "note", "its values look like email addresses")):
        col = column(result, table, name)
        assert col["personal"] == why and not F.VALUE_FIELDS.keys() & col.keys()


def test_rows_per_value_by_hand(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  boxes=("box_id INTEGER, c INTEGER", [(i, 0) for i in range(1, 31)]),
                  parts=("box_id INTEGER",
                         [(1,)] * 5 + [(2,)] * 2 + [(i,) for i in range(3, 25)]
                         + [(None,)] * 3))
    [link] = build(db).doc["links"]
    assert link["rows_per_value"] == {
        "from": {"mean": round(29 / 24, 3), "max": 5, "repeated": round(2 / 24, 4)},
        "to": {"mean": 1, "max": 1, "repeated": 0}}
    assert link["measured"]["share"] == 1 and link["measured"]["share_back"] == 0.8


def test_declared_keys_and_links(tmp_path):
    db = database(
        tmp_path / "x.sqlite",
        "CREATE TABLE customers (id INTEGER PRIMARY KEY, tier TEXT)",
        "CREATE TABLE lines (o INTEGER, n INTEGER, PRIMARY KEY (o, n))",
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, buyer INTEGER "
        "REFERENCES Customers, o INTEGER, n INTEGER, gone INTEGER REFERENCES lost(id), "
        "FOREIGN KEY (o, n) REFERENCES lines (o, n))",
        "INSERT INTO customers VALUES (1, 'a'), (2, 'b')",
        "INSERT INTO lines VALUES (1, 1), (1, 2)",
        "INSERT INTO orders VALUES (1, 1, 1, 1, 1), (2, 1, 1, 1, 1), (3, 9, 1, 2, 1)")
    result = build(db)
    assert links(result) == {("orders", "buyer", "customers", "id"),
                             ("orders", "o,n", "lines", "o,n")}
    buyer = next(x for x in result.doc["links"] if x["from"]["columns"] == ["buyer"])
    assert buyer["source"] == "declared" and "why" not in buyer
    assert buyer["measured"]["share"] == 0.5     # nothing enforced it
    assert {"what": "link", "table": "main.orders", "columns": ["gone"],
            "reason": "no such table"} in result.doc["not_checked"]


@pytest.mark.parametrize("to", ["parent (rowid)", "parent (nope)", "parent"])
def test_a_foreign_key_to_nothing_stops_nothing(tmp_path, to):
    """SQLite takes one, and reads an unknown quoted name as a text."""
    ids = [(i,) for i in range(1, 41)]
    db = database(tmp_path / "x.sqlite",
                  f"CREATE TABLE child (p INTEGER REFERENCES {to})",
                  "INSERT INTO child VALUES (1), (2), (1)",
                  parent=("x INTEGER", ids), other=("y INTEGER", ids))
    result = build(db)
    assert links(result) == set() and column(result, "other", "y")["distinct"] == 40
    assert result.doc["not_checked"] == [
        {"what": "link", "table": "main.child", "columns": ["p"],
         "to": "main.parent", "reason": "no such key"}]
    assert build(db).unchanged


def joined(db: Path, a: str, x: str, b: str, y: str) -> dict:
    """The truth, from the join itself."""
    con = sqlite3.connect(db)
    one = con.execute(
        f"SELECT (SELECT COUNT(DISTINCT {x}) FROM {a} WHERE EXISTS (SELECT 1 FROM {b} "
        f"WHERE {a}.{x} = {b}.{y})) * 1.0 / (SELECT COUNT(DISTINCT {x}) FROM {a}), "
        f"(SELECT COUNT(DISTINCT {y}) FROM {b} WHERE EXISTS (SELECT 1 FROM {a} "
        f"WHERE {a}.{x} = {b}.{y})) * 1.0 / (SELECT COUNT(DISTINCT {y}) FROM {b})"
    ).fetchone()
    most = con.execute(
        f"SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM {a} JOIN {b} "
        f"ON {a}.{x} = {b}.{y} GROUP BY {a}.rowid)").fetchone()[0]
    con.close()
    return {"share": round(one[0], 4), "share_back": round(one[1], 4), "most": most}


@pytest.mark.parametrize("a_type,a_rows,b_type,b_rows,want", [
    # `r1` meets `r1` and `R1`
    ("TEXT COLLATE NOCASE", [f"r{i % 40 + 1}" for i in range(600)],
     "TEXT", [f"{c}{i}" for c in "rR" for i in range(1, 21)],
     {"share": 0.5, "share_back": 1, "most": 2}),
    # 1 meets `1`, `001` and `00001`
    ("INTEGER", [i % 30 + 1 for i in range(600)],
     "TEXT", [f"{z}{i}" for z in ("", "00", "0000") for i in range(1, 21)],
     {"share": 0.6667, "share_back": 1, "most": 3}),
    # the key's own rule is looser than the join's
    ("TEXT", [f"{c}{i}" for c in "rR" for i in range(30)] * 2,
     "TEXT COLLATE NOCASE", [f"r{i}" for i in range(30)],
     {"share": 0.5, "share_back": 1, "most": 1}),
])
def test_two_sides_that_dont_agree_on_equal(tmp_path, a_type, a_rows, b_type,
                                            b_rows, want):
    db = database(tmp_path / "x.sqlite",
                  sale=(f"w INTEGER, region_code {a_type}", [(0, v) for v in a_rows]),
                  region=(f"region_code {b_type}, n INTEGER", [(v, 0) for v in b_rows]))
    [link] = build(db).doc["links"]
    ends = [link[e]["table"][5:] for e in ("from", "to")]
    truth = joined(db, ends[0], "region_code", ends[1], "region_code")
    assert ends == ["sale", "region"] and truth == want
    got = {"share": link["measured"]["share"], "share_back":
           link["measured"]["share_back"], "most": link["rows_per_value"]["to"]["max"]}
    assert got == truth
    assert ("counted_on_join" in link) is (want["most"] > 1)


def test_a_count_that_cant_be_right_is_not_measured(shop_db):
    """Nothing is capped at 1 to hide it."""
    class Wrong(SQLiteAdapter):
        def execute_readonly(self, sql, **kw):
            got = super().execute_readonly(sql, **kw)
            if sql.startswith("WITH x"):
                object.__setattr__(got, "rows", (
                    tuple(10**6 if name in ("ey", "pairs") else cell for name, cell
                          in zip(got.columns, got.rows[0], strict=True)),))
            return got
    result = build(shop_db, Wrong)
    assert result.doc["links"] == []
    assert "counts don't add up" in {m["reason"] for m in result.doc["not_checked"]}


KEYS = [f"K{i * 7919 % 1000003:07d}" for i in range(400)]


@pytest.mark.parametrize("visits, want", [
    # Only visits without a customer repeat: no customer does.
    ([*KEYS[:100], *KEYS[300:360] * 30], {"mean": 1, "max": 1, "repeated": 0}),
    # Every customer with a visit has 20; those without one have one each.
    ([*KEYS[:100] * 20, *KEYS[300:390]], {"mean": 20, "max": 20, "repeated": 1}),
])
def test_rows_per_value_are_those_of_the_values_in_both(tmp_path, visits, want):
    db = database(tmp_path / "x.sqlite",
                  customers=("customer_no TEXT, label TEXT", [
                      (k, f"L{i}x") for i, k in enumerate(KEYS[:300])]),
                  visits=("visit_id INTEGER, customer_no TEXT, pages INTEGER", [
                      (i * 3, k, i % 7) for i, k in enumerate(visits)]))
    build(db)
    [link] = [x for x in build(db).doc["links"] if x["from"]["table"] == "main.visits"]
    assert link["rows_per_value"] == {
        "from": want, "to": {"mean": 1, "max": 1, "repeated": 0}}
    assert "counted_on_join" not in link


def test_a_declared_link_that_meets_nothing_has_no_rows_per_value(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  customers=("customer_no TEXT PRIMARY KEY", [(k,) for k in KEYS[:50]]),
                  visits=("visit_id INTEGER, customer_no TEXT REFERENCES customers", [
                      (i, KEYS[100 + i % 30]) for i in range(90)]))
    [link] = build(db).doc["links"]
    assert link["measured"]["share"] == 0 and "rows_per_value" not in link


def test_a_link_never_mixes_two_builds(tmp_path):
    """Rows edited in place don't change the count, but a link's own
    numbers come from one look at the data, and show the edit."""
    db = database(tmp_path / "x.sqlite",
                  customer=("id INTEGER, w INTEGER", [(i, 0) for i in range(1, 101)]),
                  orders=("id INTEGER, customer_id INTEGER",
                          [(i, i % 50 + 1) for i in range(1, 601)]),
                  extra=("z INTEGER", []))
    build(db)
    con = sqlite3.connect(db)
    con.execute("UPDATE orders SET customer_id = id % 160 + 1")
    con.execute("ALTER TABLE extra ADD COLUMN w INTEGER")
    con.commit()
    con.close()
    result = build(db)
    [link] = result.doc["links"]
    truth = joined(db, "orders", "customer_id", "customer", "id")
    assert link["measured"]["share"] == truth["share"] == 0.625
    assert link["rows_per_value"]["from"]["max"] == 4
    assert column(result, "orders", "customer_id")["distinct"] == 160
    assert result.changed == 1 and build(db).unchanged


@pytest.mark.parametrize("name", [
    "num_orders", "no_of_orders", "number_of_orders", "nr_orders", "reply_count",
    "original_price", "next_due_days", "previous_orders", "duplicate_count",
    "parent_count", "prior_year_sales", "ordercount", "orderage", "orderqty",
    "orderrating", "ordertotal", "orderscount", "total_order", "max_order",
    "min_orders", "avg_order", "order_count"])
@pytest.mark.parametrize("values", [9, 200])     # few of the ids, most of them
def test_a_count_is_not_a_link(tmp_path, name, values):
    db = database(tmp_path / "x.sqlite",
                  orders=("id INTEGER, t TEXT", [(i, "x") for i in range(1, 301)]),
                  cust=(f"id INTEGER, {name} INTEGER",
                        [(i, i % values + 1) for i in range(1, 301)]))
    assert links(build(db)) == set()


@pytest.mark.parametrize("name", ["orderid", "orderno", "ordercode", "ordernum",
                                  "orders_ref", "max_order_id", "orde"])
def test_an_id_word_run_on_is_still_a_name(tmp_path, name):
    db = database(tmp_path / "x.sqlite",
                  orders=("id INTEGER, t TEXT", [(i, "x") for i in range(1, 301)]),
                  cust=(f"w TEXT, {name} INTEGER",
                        [("x", i % 9 + 1) for i in range(1, 301)]))
    assert links(build(db)) == {("cust", name, "orders", "id")}


@pytest.mark.parametrize("name,joins", [
    ("customerage", False), ("customerscore", False), ("customerid", True),
    ("customerref", True), ("customerno", True)])
def test_what_is_left_of_a_name_against_a_key_named_run_on(tmp_path, name, joins):
    """The key is `customerid`, not `id`: the same rule for what is left."""
    db = database(tmp_path / "x.sqlite",
                  shoppers=("customerid INTEGER, t TEXT",
                            [(i, "x") for i in range(1, 301)]),
                  sales=(f"w TEXT, {name} INTEGER",
                         [("x", i % 200 + 1) for i in range(1, 601)]))
    assert links(build(db)) == ({("sales", name, "shoppers", "customerid")}
                                if joins else set())


def test_a_column_with_no_values_shifts_nothing(tmp_path):
    db = database(tmp_path / "x.sqlite", t=(
        "a INTEGER, gone INTEGER, b INTEGER, c TEXT, none DECIMAL(9,2), d REAL",
        [(i, None, i % 7 + 100, f"k{i:02d}", None, i / 2) for i in range(60)]))
    result = build(db)
    assert {n: column(result, "t", n).get("distinct") for n in "abcd"} == {
        "a": 60, "b": 7, "c": 60, "d": 60}
    assert column(result, "t", "gone") == {"nulls": 60, "distinct": 0, "whole": False}
    assert column(result, "t", "b")["values"] == list(range(100, 107))
    assert column(result, "t", "c")["max_length"] == 3
    assert column(result, "t", "d")["nulls"] == 0


@pytest.mark.parametrize("change", [lambda r: r[:-1], lambda r: (*r, 0)])
def test_a_cell_too_few_or_too_many_is_an_error(shop_db, change):
    """Never a neighbour's number."""
    class Wrong(SQLiteAdapter):
        def execute_readonly(self, sql, **kw):
            got = super().execute_readonly(sql, **kw)
            if "COUNT(DISTINCT" in sql:
                object.__setattr__(got, "rows", (change(got.rows[0]),))
            return got
    with pytest.raises(ValueError, match="zip"):
        build(shop_db, Wrong, fresh=True)


def test_large_whole_numbers_are_whole(tmp_path):
    first = 1_200_000_000_000_000_001
    db = database(tmp_path / "x.sqlite", tw=(
        "tweet_id INTEGER, half REAL", [(first + i * 7, i / 2) for i in range(60)]))
    result = build(db)
    assert column(result, "tw", "tweet_id")["whole"] is True
    assert column(result, "tw", "half")["whole"] is False
    assert keys(result, "tw")[0] == ["tweet_id"]


# -- what isn't a link or a key ------------------------------------------------------

def test_columns_that_count_from_one_dont_match_by_accident(tmp_path):
    n = [(i, i % 9, i % 30) for i in range(1, 301)]
    db = database(tmp_path / "x.sqlite",
                  invoices=("id INTEGER, floor INTEGER, quantity INTEGER", n),
                  devices=("id INTEGER, slot INTEGER, quantity INTEGER", n),
                  # steps of ten: shifted by one they'd never meet
                  tens=("tens_id INTEGER, x INTEGER",
                        [(i * 10, i) for i in range(1, 301)]),
                  other=("reading INTEGER", [(i * 10,) for i in range(1, 101)]))
    result = build(db)
    assert links(result) == set() and result.doc["near_copies"] == []


def test_sparse_values_are_evidence_and_holes_are_tolerated(tmp_path):
    ids = [i * i * 7 + 1000 for i in range(400)]
    db = database(tmp_path / "x.sqlite",
                  parcels=("w INTEGER, tracking INTEGER", [(0, i) for i in ids]),
                  scans=("item INTEGER", [(i,) for i in ids[:100] * 2] + [(3,), (4,)]),
                  strays=("w INTEGER, item INTEGER", [(0, i) for i in ids[:100]]
                          + [(0, i) for i in range(60)]))
    # `tracking` isn't first, nor named as an id, and nobody declared it
    assert links(build(db)) == set()
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE parcels RENAME COLUMN tracking TO tracking_no")
    con.close()
    result = build(db, fresh=True)
    assert links(result) == {("scans", "item", "parcels", "tracking_no")}
    assert result.doc["links"][0]["measured"]["share"] == 0.9804


@pytest.mark.parametrize("name,table,key,want", [
    ("customer_id", "customers", "id", "named after the table"),
    ("CustomerID", "Customers", "ID", "named after the table"),
    ("customerid", "customers", "customerid", "named after the table"),
    ("billing_customer_id", "customers", "id", "named after the table"),
    ("cust_no", "customers", "id", "named after the table"),
    ("customer_id", "crm_customers", "id", "named after the table"),
    ("player_2", "players", "id", "named after the table"),
    ("sku", "products", "sku", "same name"),
    ("order_id", "order_items", "id", None),
    ("customer_type_id", "customers", "id", None),
    ("comment_count", "comments", "id", None),
    ("votes", "votes", "id", None),
    ("id", "customers", "id", None),
    ("buyer", "customers", "id", None),
    ("num_customers", "customers", "id", None),
    ("number_of_customers", "customers", "id", None),
    ("parent_id", None, "id", "refers to its own table"),
    ("reports_to", None, "id", "refers to its own table"),
    ("parent_fact", None, "id", "refers to its own table"),
    ("previous_orders", None, "id", None),
    ("original_price", None, "id", None),
])
def test_names(name, table, key, want):
    def col(t, n):
        one = M.Table(meta=None, bare=t, sql_name=t, is_view=False, digest="",
                      entry={}, families={})
        return L.Column(one, n, "number", {}, False, L.core(n))
    x, k = col("facts", name), col(table or "facts", key)
    if table is None:
        k.table = x.table
    assert L.names_fit(x, k) == want


@pytest.mark.parametrize("name", ["customer_id", "customerId", "customerid",
                                  "CUSTOMERID", "customers"])
def test_the_core_of_a_name(name):
    assert L.core(name) == ["customer"]


def test_a_pair_is_a_key_only_when_chance_would_repeat_it(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  grades=("student INTEGER, course INTEGER, mark INTEGER",
                          [(s, c, (s * c) % 5) for s in range(100) for c in range(5)]),
                  # nearly every value differs: together unique, by accident
                  noise=("a INTEGER, b INTEGER",
                         [(i * 7 % 190, i * 13 % 187) for i in range(200)]))
    result = build(db)
    assert keys(result, "grades") == [["student", "course"]]
    assert keys(result, "noise") == []


def test_pairs_have_a_limit_and_say_so(tmp_path, monkeypatch):
    monkeypatch.setattr(M, "MAX_PAIR_TRIES", 2)
    cols = ", ".join(f"c{i} INTEGER" for i in range(8))
    rows = [tuple(i // 3 % (30 + k) for k in range(8)) for i in range(600)]
    result = build(database(tmp_path / "x.sqlite", wide=(cols, rows)))
    [missed] = result.doc["not_checked"]
    assert missed["what"] == "two-column keys" and missed["reason"] == "too many"
    assert missed["count"] > 1


def test_an_empty_twin_is_a_near_copy(tmp_path):
    cols = "id INTEGER, city TEXT, opened DATE, beds INTEGER"
    db = database(tmp_path / "x.sqlite",
                  hotels=(cols, [(i, f"c{i}", S.day(i), i % 5) for i in range(40)]),
                  hotels2=(cols.upper(), []),
                  motels=("id INTEGER, city INTEGER, stars REAL, name TEXT", []))
    [copy] = build(db).doc["near_copies"]
    assert copy["tables"] == ["main.hotels", "main.hotels2"]
    assert copy["rows"] == [40, 0] and copy["score"] == 1 and "key" not in copy


def test_generated_columns_are_measured(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  "CREATE TABLE g (id INTEGER PRIMARY KEY, e TEXT, low TEXT "
                  "GENERATED ALWAYS AS (LOWER(e)) STORED UNIQUE, "
                  "twice INTEGER AS (id * 2) VIRTUAL)",
                  "CREATE VIRTUAL TABLE docs USING fts5(body)",
                  t=("a INTEGER", [(1,)]))
    con = sqlite3.connect(db)
    con.executemany("INSERT INTO g (id, e) VALUES (?, ?)",
                    [(i, f"K{i}") for i in range(30)])
    con.commit()
    con.close()
    result = build(db)
    assert column(result, "g", "twice")["values"][-1] == 58
    assert column(result, "g", "low")["distinct"] == 30
    entry = result.doc["tables"]["main.g"]
    assert entry["declared"]["keys"] == [["id"], ["low"]]
    assert list(result.doc["tables"]["main.docs"]["declared"]["columns"]) == ["body"]


def test_a_computed_column_beside_a_personal_one_keeps_no_values(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  "CREATE TABLE f (id INTEGER, shade TEXT, kind TEXT, norm TEXT "
                  "GENERATED ALWAYS AS (LOWER(shade)) STORED, n INTEGER AS (id + 0))",
                  "CREATE TABLE g (id INTEGER, shade TEXT, norm TEXT AS (LOWER(shade)))")
    con = sqlite3.connect(db)
    con.executemany("INSERT INTO f (id, shade, kind) VALUES (?, ?, ?)",
                    [(i, f"ZSH{i % 3}", f"k{i % 2}") for i in range(30)])
    con.executemany("INSERT INTO g (id, shade) VALUES (?, ?)",
                    [(i, f"plain{i % 3}") for i in range(30)])
    con.commit()
    con.close()
    for private in ({"f": {"shade"}}, {}):       # a mark stays
        result = build(db, private=private, fresh=True)
        assert "zsh" not in Path(result.path).read_text(encoding="utf-8").lower()
        assert column(result, "f", "norm")["personal"] == F.COMPUTED
        assert not {"min", "max", "values"} & column(result, "f", "n").keys()
        assert column(result, "f", "kind")["values"] == ["k0", "k1"]
        assert column(result, "g", "norm")["values"] == ["plain0", "plain1", "plain2"]


def test_unique_apart_from_empty_cells(tmp_path):
    """A code list with one NULL: others point at it. It is no key."""
    codes = [(None if n == 5 else f"K{n:03d}", f"name {n}") for n in range(128)]
    sparse = [(f"J{n:03d}" if n < 60 else None, n % 3) for n in range(128)]
    db = database(tmp_path / "x.sqlite",
                  areas=("area_code TEXT, label TEXT", codes),
                  sites=("site_no INTEGER, area_code TEXT, zone_code TEXT", [
                      (n, f"K{n % 100 + 10:03d}", f"J{n % 50:03d}") for n in range(300)]),
                  zones=("zone_code TEXT, size INTEGER", sparse))
    result = build(db)
    assert keys(result, "areas") == [["label"]]
    assert column(result, "areas", "area_code")["unique_where_filled"] is True
    assert column(result, "zones", "zone_code")["unique_where_filled"] is True
    [link] = [x for x in result.doc["links"] if x["from"]["columns"] == ["area_code"]]
    assert link["kind"] == "unique where filled"
    assert link["to"] == {"table": "main.areas", "columns": ["area_code"]}
    assert link["rows_per_value"]["to"]["max"] == 1
    # Mostly empty, it says little: the two names are the same, no more.
    assert [x["kind"] for x in result.doc["links"]
            if x["from"]["columns"] == ["zone_code"]] == ["no key"]


def test_a_short_and_a_full_list_of_the_same_things(tmp_path):
    def rows(n, step=17):
        return [(1000 + (i * i * 7 + step * i) % 9973, f"z{i % 5}", i % 3)
                for i in range(n)]

    def team(i):
        return 50 + (i * i * 11 + i) % 7919
    db = database(
        tmp_path / "x.sqlite",
        # of one shape, so near-copies too
        active_depts=("dept INTEGER, area TEXT, grade INTEGER", rows(30)),
        all_depts=("dept INTEGER, area TEXT, grade INTEGER", rows(200)),
        # not first, not named as an id
        few=("note TEXT, team INTEGER", [(f"n{i % 4}", team(i)) for i in range(40)]),
        many=("memo TEXT, team INTEGER", [(f"m{i % 4}", team(i)) for i in range(90)]),
        # a rank is unique in both, and says nothing
        cups=("city TEXT, rank INTEGER", [(f"c{i % 4}", i + 1) for i in range(40)]),
        games=("town TEXT, rank INTEGER", [(f"t{i % 4}", i + 1) for i in range(90)]))
    result = build(db)
    assert links(result) == {("active_depts", "dept", "all_depts", "dept"),
                             ("few", "team", "many", "team")}
    assert {x["measured"]["share"] for x in result.doc["links"]} == {1}


# A column that numbers the rows of every lookup table, in each way people do.
SORT_ORDERS = {
    "tens": ("INTEGER", lambda i: 10 * (i + 1)),
    "fives": ("INTEGER", lambda i: 5 * (i + 1)),
    "hundreds": ("INTEGER", lambda i: 100 * (i + 1)),
    "ones": ("INTEGER", lambda i: i + 1),
    "from 0": ("INTEGER", lambda i: 10 * i),
    "from 1000": ("INTEGER", lambda i: 1000 + 10 * i),
    "one gap": ("INTEGER", lambda i: 10 * (i + 1 + (i > 8))),
    "many gaps": ("INTEGER", lambda i: 10 * (i + 1 + i // 3)),
    # most gaps are 20, but only tens hold them all
    "uneven gaps": ("INTEGER", lambda i: 10 * (i + 1 + 2 * i // 3)),
    "9999 for other": ("INTEGER", lambda i: 10 * (i + 1) if i != 3 else 9999),
    "one put between": ("INTEGER", lambda i: 10 * (i + 1) if i != 7 else 83),
    "text 01": ("TEXT", lambda i: f"{i + 1:02d}"),
    "text 010": ("TEXT", lambda i: f"{10 * (i + 1):03d}"),
}


@pytest.mark.parametrize("kind", SORT_ORDERS)
def test_a_sort_order_in_every_lookup_table_links_nothing(tmp_path, kind):
    type_, number = SORT_ORDERS[kind]
    many = 60 if kind in ("tens", "text 01") else 12    # 60: some as long as others
    tables, rng = {}, random.Random(1)
    for t in range(many):
        word = chr(97 + t // 26) + chr(97 + t % 26) + chr(97 + t * 7 % 26) * 2
        tables[f"{word}_list"] = (
            f"{word}_code TEXT, name TEXT, sort_order {type_}",
            [(f"{word}{i:03d}", f"{word} label {i}", number(i))
             for i in range(20 + t * 7 % 40)])
    lookups = list(tables.items())
    for n in range(many // 10 + 1):
        mine = lookups[n * 10:n * 10 + 10]
        if mine:
            tables[f"fact{n}"] = (
                ", ".join(["id INTEGER", *(c.split(",")[0] for _t, (c, _r) in mine)]),
                [(i, *(rng.choice(rows)[0] for _t, (_c, rows) in mine))
                 for i in range(300)])
    result = build(database(tmp_path / "x.sqlite", **tables))
    found = links(result)
    assert len(found) == many and {x[1] for x in found} == {
        cols.split()[0] for _t, (cols, _r) in lookups}
    assert result.doc["groups"] == []
    # Said, but not once for every table.
    maybe = result.doc["cant_tell"]
    assert {(c["column"], c["why"]) for c in maybe} == {("sort_order", F.ROW_NUMBERS)}
    assert len(maybe) == L.CANT_TELL < result.doc["cant_tell_more"] < many


def test_a_plain_name_that_counts_in_tens_is_said(tmp_path):
    """An account number from 1000 in tens is no different from a
    `sort_order`: not a link, but not left out without a word."""
    def accounts(n, rows):
        return [(f"t{rows}-{i}", 1000 + 10 * (i % n)) for i in range(rows)]
    db = database(tmp_path / "x.sqlite",
                  chart=("title TEXT, gl INTEGER", accounts(40, 40)),
                  budget=("memo TEXT, gl INTEGER", accounts(30, 30)),
                  ledger=("entry TEXT, gl INTEGER, old_gl INTEGER, half_gl INTEGER",
                          [(e, gl, gl + 150, 1000 + 5 * (i % 60))
                           for i, (e, gl) in enumerate(accounts(25, 300))]))
    result = build(db)
    assert links(result) == set()
    assert result.doc["cant_tell"] == [
        {"table": f"main.{t}", "column": c, "keys_that_fit": n, "why": F.ROW_NUMBERS}
        for t, c, n in (("ledger", "gl", 2), ("ledger", "old_gl", 1), ("budget", "gl", 1))]
    assert result.doc["cant_tell_more"] == 0
    assert "can't tell   3 number columns may point" in "\n".join(
        M.summary_lines("x", result))


def test_a_number_that_says_how_many_isnt_listed(tmp_path):
    db = database(tmp_path / "x.sqlite", **{
        w: (f"{w}_code TEXT, points INTEGER",
            [(f"{w}{i:03d}", 10 * (i + 1)) for i in range(n)])
        for w, n in (("red", 30), ("blue", 40))})
    doc = build(db).doc
    assert doc["links"] == doc["cant_tell"] == []


def test_a_key_that_starts_by_counting_is_still_a_key(tmp_path):
    """Its smallest numbers count in tens, all of them don't."""
    rng = random.Random(3)
    numbers = [10 * (i + 1) for i in range(1199)] + sorted(
        rng.sample(range(12_000, 900_000), 1500))
    db = database(tmp_path / "x.sqlite",
                  full=("title TEXT, gl INTEGER",
                        [(f"t{i}", n) for i, n in enumerate(numbers)]),
                  short=("memo TEXT, gl INTEGER",
                         [(f"m{i}", n) for i, n in enumerate(
                             numbers[:1199] + rng.sample(numbers[1199:], 800))]))
    assert links(build(db)) == {("short", "gl", "full", "gl")}


@pytest.mark.parametrize("unread", (["red"], ["blue"], ["blue", "red"]))
def test_numbers_that_cant_be_read_link_nothing_by_name(tmp_path, unread):
    """Whether they only count isn't known then: no link, no claim that they
    do, and the column is named as not looked at."""
    db = database(tmp_path / "x.sqlite", **{
        w: (f"{w}_code TEXT, place INTEGER",
            [(f"{w}{i:03d}", 10 * (i + 1)) for i in range(n)])
        for w, n in (("red", 30), ("blue", 40))})
    result = build(db, failing(
        lambda sql: sql.endswith(f"LIMIT {L.STEPS}") and any(
            f'"{t}"' in sql for t in unread),
        errors.QueryTimeout("x")))
    assert links(result) == set() and result.doc["cant_tell"] == []
    assert sorted((m["table"], m["columns"], m["reason"])
                  for m in result.doc["not_checked"]) == [
        (f"main.{t}", ["place"], "timed out") for t in unread]


def test_a_sort_order_copied_into_a_fact_links_nothing(tmp_path):
    db = database(
        tmp_path / "x.sqlite",
        **{w: (f"{w}_code TEXT, sort_order INTEGER",
               [(f"{w}{i:03d}", 10 * (i + 1)) for i in range(n)])
           for w, n in (("red", 30), ("blue", 40))},
        sales=("id INTEGER, sort_order INTEGER, red_sort_order INTEGER",
               [(i, 10 * (i % 30 + 1), 10 * (i % 30 + 1)) for i in range(300)]))
    assert links(build(db)) == set()


def test_a_fact_still_points_at_a_lookup_numbered_in_text(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  regions=("label TEXT, band TEXT",
                           [(f"r{i}", f"{i + 1:02d}") for i in range(30)]),
                  levels=("title TEXT, band TEXT",
                          [(f"l{i}", f"{i + 1:02d}") for i in range(40)]),
                  sales=("id INTEGER, band TEXT",
                         [(i, f"{i % 30 + 1:02d}") for i in range(300)]))
    assert links(build(db)) == {("sales", "band", "regions", "band"),
                                ("sales", "band", "levels", "band")}


def test_a_group_holds_only_columns_that_compare_equal(tmp_path):
    """'01001' and '1001' both equal the number 1001, not each other. Nor do
    two texts that each equal a third under its own rule."""
    n = range(1001, 1061)
    words_ = [f"Ab{i}x" for i in n]
    db = database(
        tmp_path / "x.sqlite",
        region=("zip TEXT, label TEXT", [(f"0{i}", f"r{i}") for i in n]),
        area=("zip TEXT, title TEXT", [(f"0{i}", f"a{i}") for i in n]),
        office=("zip INTEGER, boss TEXT", [(i, f"b{i}") for i in n]),
        orders=("zip TEXT, buyer TEXT", [(f"{i}", f"o{i}") for i in n]),
        raw=("zip, n6 REAL", [(i, .5) for i in n]),             # no type: as it comes
        typed=("zip, n7 REAL", [(f"{i}", .5) for i in n]),
        loose=("word TEXT COLLATE NOCASE, n1 REAL", [(w, .5) for w in words_]),
        lower=("word TEXT, n2 REAL", [(w.lower(), .5) for w in words_]),
        upper=("word TEXT, n3 REAL", [(w.upper(), .5) for w in words_]),
        again=("word TEXT, n4 REAL", [(w.upper(), .5) for w in words_]),
        ends=("word TEXT COLLATE RTRIM, n5 REAL", [(w.upper(), .5) for w in words_]))
    result = build(db)
    groups = [{m["table"][5:] for m in g["columns"]} for g in result.doc["groups"]]
    assert sorted(map(sorted, groups)) == [["again", "upper"], ["area", "region"]]
    direct = {frozenset((a, b)) for a, _c, b, _d in links(result)}
    assert {frozenset(p) for p in (("office", "orders"), ("loose", "lower"))} <= direct
    # A group is still linked to the others, and what a link says is true.
    for one, group in (("office", {"area", "region"}), ("loose", {"again", "upper"})):
        assert any(one in pair and pair & group for pair in direct)
    con = sqlite3.connect(db)
    for link in result.doc["links"]:
        a, b = link["from"], link["to"]
        assert con.execute(
            f"SELECT COUNT(DISTINCT a.{a['columns'][0]}) FROM {a['table']} a JOIN "
            f"{b['table']} b ON a.{a['columns'][0]} = b.{b['columns'][0]}"
        ).fetchone()[0] == 60 * link["measured"]["share"]


def test_a_group_is_one_set_for_all_its_columns():
    """A set for each would be millions of numbers for a wide schema."""
    groups = [[object() for _ in range(n)] for n in (500, 3)]
    peers = L._peers(groups)
    assert [peers[id(g[0])] for g in groups] == [set(map(id, g)) for g in groups]
    assert len(peers) == 503 and len({id(s) for s in peers.values()}) == 2


def test_a_cut_down_copy(tmp_path):
    wide = ", ".join(f"f{i} TEXT" for i in range(47))
    small = ", ".join(f"f{i} TEXT" for i in range(19)) + ", own TEXT"
    few = ", ".join(f"f{i} TEXT" for i in range(5))
    db = database(tmp_path / "x.sqlite", wide=(wide, []), small=(small, []),
                  few=(few, []))
    [copy] = build(db).doc["near_copies"]
    assert copy["kind"] == "most of its columns are in"
    assert copy["tables"] == ["main.small", "main.wide"]
    assert copy["contained"] == .95 and copy["score"] == round(19 / 48, 3)
    assert copy["only_in"][0] == ["own"] and len(copy["only_in"][1]) == 28


def test_a_key_on_a_column_the_catalog_hides(shop_db):
    """Whatever the reason: the build goes on without that key."""
    class Hides(SQLiteAdapter):
        def introspect_schema(self, **kw):
            return [replace(m, unique_keys=(("hidden",), ("id",)))
                    if m.relation == "main.customers" else m
                    for m in super().introspect_schema(**kw)]
    doc = build(shop_db, Hides, fresh=True).doc
    assert doc["tables"]["main.customers"]["declared"]["keys"] == [["id"]]


def test_links_to_a_list_too_short_for_a_key(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  statuses=("id INTEGER, label TEXT", [(i, f"s{i}") for i in range(1, 6)]),
                  jobs=("status_id INTEGER, size INTEGER",
                        [(1 + i % 4, i % 3) for i in range(50)]))
    result = build(db)
    [link] = result.doc["links"]
    assert links(result) == {("jobs", "status_id", "statuses", "id")}
    assert link["kind"] == "no key"
    assert link["rows_per_value"]["to"] == {"mean": 1, "max": 1, "repeated": 0}


# -- odd data --------------------------------------------------------------------------

def test_odd_values_in_odd_columns(tmp_path):
    rows = [(i, "x@example.com" if i == 3 else i, None, float("inf") if i == 1 else 0.5,
             "0000-00-00" if i % 2 else "2024-02-30", f"a{i % 3}\x1b[31m\n",
             "status", b"\xff\x00", f"note {S.PRIVATE[0]}" if i == 9 else "no")
            for i in range(60)]
    db = database(tmp_path / "x.sqlite", mixed=(
        "id INTEGER, n INTEGER, blank TEXT, f REAL, d DATE, ctl TEXT, "
        "status TEXT, raw BLOB, remark DATE", rows))
    result = build(db)
    assert column(result, "mixed", "blank")["distinct"] == 0
    n = column(result, "mixed", "n")
    assert n == {"nulls": 0, "distinct": 60, "whole": False}
    assert column(result, "mixed", "f")["values"] == [0.5, "inf"]
    d = column(result, "mixed", "d")
    assert (d["min"], d["max"]) == ("0000-00-00", "2024-02-30")
    assert column(result, "mixed", "ctl")["values"][0] == "a0\x1b[31m\n"
    assert column(result, "mixed", "status")["values"] == ["status"]
    assert column(result, "mixed", "raw") == {"nulls": 0}
    # text in a DATE column: never a smallest or largest
    assert not {"min", "max"} & column(result, "mixed", "remark").keys()
    raw = Path(result.path).read_bytes()
    assert b"\x1b" not in raw and b"x@example.com" not in raw


@pytest.mark.parametrize("name,cell,why", [
    ("c", "Contact: ada@example.com", "email addresses"),
    ("c", "<ada@example.com>", "email addresses"),
    ("c", "DB_PASSWORD=zebra", "passwords or keys"),
    ("c", '{"password": "zebra"}', "passwords or keys"),
    ("c", "Server=a;Password=b;", "passwords or keys"),
    ("c", "Bearer abcdef12", "passwords or keys"),
    ("c", "ssh-rsa AAAAB3", "passwords or keys"),
    ("c", "https://hooks.slack.com/services/T0", "passwords or keys"),
    ("c", "ASIAIOSFODNN7EXAMPLE", "passwords or keys"),
    ("c", "from 10.9.8.7 at noon", "network addresses"),
    ("c", "call Bo, 0171 555 1234", "phone numbers"),
    ("c", "555-123-4567", "phone numbers"), ("c", "(555) 123-4567", "phone numbers"),
    ("c", "Bo: 555 123 4567 x2", "phone numbers"), ("c", "0171 555 1234", "phone numbers"),
    ("c", "0171/5551234", "phone numbers"), ("c", "01715551234", "phone numbers"),
    ("c", "5552234567", "phone numbers"),
    ("c", "192-14-9602", "account or identity numbers"),
    ("c", "ssn 192-14-9602.", "account or identity numbers"),
    ("c", "GB29 NWBK 6016 1331 9268 19", "account or identity numbers"),
    ("c", "to de89370400440532013000 today", "account or identity numbers"),
    ("c", "2001:db8::8a2e:370:7334", "network addresses"),
    ("c", "from fe80::1 today", "network addresses"),
    ("c", "2001:0db8:85a3:0000:0000:8a2e:0370:7334", "network addresses"),
    ("c", "card 4111 1111 1111 1111", "card numbers"),
    ("c", 4111111111111111, "card numbers"),
    ("c", "Called about the invoice, will pay on Friday", "long text"),
    ("card_no", 12, "by its name"), ("cc_num", 12, "by its name"),
    ("account_number", 12, "by its name"), ("ip_addr", "x", "by its name"),
    ("mrn", 5, "by its name"), ("nino", "x", "by its name"),
    ("first", "x", "by its name"), ("nickname", "x", "by its name"),
    ("session", "x", "by its name"), ("auth_code", "x", "by its name"),
    ("cookie", "x", "by its name"), ("pw", "x", "by its name"),
    # ordinary columns keep their list
    ("c", "ASIAN", None), ("c", "2024-01-01 12:30", None), ("c", "3.11.4", None),
    ("c", "Week of 2024-01-01", None), ("c", "Home & Garden", None),
    ("c", 4111111111111112, None), ("c", 1700000000000000, None),
    ("c", "12:30:59", None), ("c", "std::abs", None), ("c", "::", None),
    ("c", "900-14-9602", None), ("c", "12345678", None),
    ("c", "GB28NWBKLMNQRSTUVW", None), ("c", "AB12CDEF3456789X", None),
    ("c", "0000012345", None), ("c", "2024-03", None), ("c", "1:2", None),
    ("c", "x" * 60, None), ("card_type", "gold", None),
    ("session_count", 3, None), ("account_id", 12, None), ("pinned", "no", None),
])
def test_what_looks_personal(tmp_path, name, cell, why):
    db = database(tmp_path / "x.sqlite", t=(
        f"{name} {'TEXT' if isinstance(cell, str) else 'INTEGER'}, w INTEGER",
        [(cell, 1)] * 3))
    col = column(build(db), "t", name)
    if why is None:
        assert col["values"] == [cell] and "personal" not in col
    else:
        assert why in col["personal"] and not F.VALUE_FIELDS.keys() & col.keys()


def test_a_card_number_is_not_a_smallest_or_largest(tmp_path):
    cards = [4111111111111111 + 10 * i for i in range(60)]
    db = database(tmp_path / "x.sqlite", t=("n INTEGER", [(c,) for c in cards]))
    col = column(build(db), "t", "n")
    assert col == {"nulls": 0, "distinct": 60, "whole": True,
                   "personal": "its values look like card numbers"}


def test_a_list_that_cant_be_kept_says_why(tmp_path):
    db = database(tmp_path / "x.sqlite", t=(
        "a INTEGER, b TEXT", [(1, f"a\0{i % 2}") for i in range(30)]
        + [(b"\x01", "a")]))
    result = build(db)
    assert {(m["what"], *m["columns"], m["reason"])
            for m in result.doc["not_checked"]} == {
        ("columns", "a", "not text"), ("columns", "b", "not text")}


def test_passwords_keys_and_unreadable_text(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  settings=("kind TEXT, value TEXT, api_key TEXT, "
                            "password_hash TEXT, pinned TEXT, key_kind TEXT",
                            [("a", "sk_live_abc", "k1", "h", "no", "api")]),
                  bad=("id INTEGER, nul TEXT, t TEXT",
                       [(i, f"a\0b{i % 2}", "x") for i in range(30)]))
    con = sqlite3.connect(db)
    con.execute("UPDATE bad SET t = CAST(X'FF6162' AS TEXT)")   # not UTF-8
    con.commit()
    con.close()
    result = build(db)
    assert column(result, "settings", "value")["personal"] == \
        "its values look like passwords or keys"
    for name in ("api_key", "password_hash"):
        assert column(result, "settings", name)["personal"] == "by its name"
    assert column(result, "settings", "pinned")["values"] == ["no"]
    assert column(result, "settings", "key_kind")["values"] == ["api"]
    assert "values" not in column(result, "bad", "nul")      # SQLite cuts at NUL
    assert "values" not in column(result, "bad", "t")
    assert keys(result, "bad") == [["id"]]


def test_the_database_decides_what_is_equal(tmp_path):
    codes = [f"ab{i:03d}" for i in range(40)]
    db = database(tmp_path / "x.sqlite",
                  kits=("kit_code TEXT COLLATE NOCASE, z TEXT",
                        [(c.upper(), "z") for c in codes]),
                  uses=("kit_code TEXT COLLATE NOCASE, how TEXT COLLATE NOCASE",
                        [(c if i % 2 else c.upper(), "Cut" if i % 2 else "cut")
                         for i, c in enumerate(codes * 3)]),
                  exact=("kit_code TEXT, n INTEGER", [(c, 1) for c in codes * 2]))
    result = build(db)
    assert column(result, "uses", "kit_code")["distinct"] == 40
    assert column(result, "uses", "how")["values"] == ["Cut"]   # one, spelled once
    [link] = result.doc["links"]
    assert link["from"]["table"] == "main.uses" and link["measured"]["share"] == 1


def groups(result) -> list[set[str]]:
    return [{f"{m['table'][5:]}.{m['column']}" for m in g["columns"]}
            for g in result.doc["groups"]]


def test_columns_with_the_same_values_are_one_group(tmp_path):
    codes = [f"RX-{i * i:06d}" for i in range(300)]
    tables = {f"part{n:02d}": (f"p{n}link TEXT, v{n} INTEGER", [(c, 7) for c in codes])
              for n in range(12)}
    tables["scans"] = ("p3code TEXT, n INTEGER", [(c, 1) for c in codes[:200] * 3])
    tables["repeats"] = ("thing TEXT, n INTEGER", [(c, 1) for c in codes * 2])
    result = build(database(tmp_path / "x.sqlite", **tables))
    [group] = result.doc["groups"]
    assert groups(result) == [{f"part{n:02d}.p{n}link" for n in range(12)}
                              | {"repeats.thing"}]
    assert group["distinct"] == 300 and group["source"] == "measured"
    assert group["columns"][0]["rows_per_value"] == {"mean": 1, "max": 1, "repeated": 0}
    assert group["columns"][-1]["rows_per_value"]["max"] == 2     # repeats, last
    # a smaller column gets one link, not twelve, and nothing hits the limit
    [link] = result.doc["links"]
    assert link["from"]["table"] == "main.scans"
    assert link["to"]["columns"] == ["p3link"]              # the closest name
    assert result.doc["not_checked"] == []


CODES = [f"{'Ab' if i else 'AB'}-{i * 7919 % 9973:05d}" for i in range(60)]


def test_a_group_says_whether_its_values_are_spelled_alike(tmp_path):
    """The first and the last are, so one or two in the middle decide it. One
    column of three is enough, and the group stays one."""
    codes = sorted(CODES)
    odd = [c.upper() if i in (20, 41) else c for i, c in enumerate(codes)]

    def made(name, *sides):
        result = build(database(tmp_path / f"{name}.sqlite", **{
            f"t{n}": (f"code TEXT COLLATE NOCASE, v{n} REAL", [
                (c, i / 7 + n) for i, c in enumerate(side)]) for n, side in enumerate(sides)}))
        [group] = result.doc["groups"]
        assert len(group["columns"]) == len(sides) and group["distinct"] == 60
        return group["same_spelling"]
    assert made("two", codes, codes[::-1]) is True
    assert made("apart", codes, odd) is False and made("back", odd, codes) is False
    for n in range(3):
        sides = [codes] * 3
        sides[n] = odd
        assert made(f"three{n}", *sides) is False
    # Both spellings in each is alike; in one of them, no.
    assert made("more", codes, codes + [odd[20]], codes) is False


def test_facts_from_before_the_spelling_was_stored_get_it(tmp_path, monkeypatch):
    """The links are worked out again; no table is read again."""
    db = database(tmp_path / "x.sqlite", **{
        f"t{n}": (f"code TEXT COLLATE NOCASE, v{n} REAL", [
            (c.upper() if n and i == 20 else c, i / 7 + n)
            for i, c in enumerate(sorted(CODES))]) for n in range(2)})
    with monkeypatch.context() as patch:
        patch.setattr(L, "FORMAT", 10)
        old = build(db)
    new = build(db)
    assert new.reused == 2 and not new.changed
    assert new.doc["links_digest"] != old.doc["links_digest"]
    assert [g["same_spelling"] for g in new.doc["groups"]] == [False]


def test_texts_with_spaces_after_them_are_no_group_on_sqlite(tmp_path):
    """Their hashes differ there. They are linked, and the link says how each
    side compares; on MySQL they are a group that isn't spelled alike."""
    codes = sorted(CODES)
    result = build(database(
        tmp_path / "x.sqlite", a=("code TEXT COLLATE RTRIM, x REAL", [
            (c, i / 3) for i, c in enumerate(codes)]),
        b=("code TEXT COLLATE RTRIM, y REAL", [
            (c + " " * (i == 20), i / 7) for i, c in enumerate(codes)])))
    [link] = result.doc["links"]
    assert result.doc["groups"] == []
    assert link["text_rules"] == {"from": "rtrim text", "to": "rtrim text"}


def test_numbers_are_always_spelled_alike(tmp_path):
    n = [1000 + i * 7919 for i in range(60)]
    result = build(database(
        tmp_path / "x.sqlite", a=("kit_id INTEGER, x REAL", [(i, i / 3) for i in n]),
        b=("kit_id INTEGER, y REAL", [(i, i / 7) for i in n]),
        c=("kit_id NUMERIC, z REAL", [(i, i / 9) for i in n])))
    [group] = result.doc["groups"]
    assert len(group["columns"]) == 3 and group["same_spelling"] is True


def test_a_link_of_two_texts_says_which_values_each_calls_equal(tmp_path):
    codes = sorted(CODES)
    kinds = {"plain": "TEXT", "again": "VARCHAR(20)", "free": "TEXT COLLATE NOCASE",
             "trim": "TEXT COLLATE RTRIM", "bare": ""}
    db = database(tmp_path / "x.sqlite", kit=("kit_code TEXT, v REAL", [
        (c, i / 7) for i, c in enumerate(codes)]), num=("kit_id INTEGER, w REAL", [
            (1000 + i * 7919, i / 9) for i in range(60)]), **{
        name: (f"kit_code {kind}, n INTEGER, kit_id INTEGER", [
            (codes[i % 50], 1, 1000 + i % 50 * 7919) for i in range(200)])
        for name, kind in kinds.items()})
    got = {(x["from"]["table"][5:], x["from"]["columns"][0]): x
           for x in build(db).doc["links"]}
    said = {name: got[name, "kit_code"]["text_rules"] for name in kinds}
    assert {x["to"] for x in said.values()} == {"binary text"}
    assert {name: x["from"] for name, x in said.items()} == {
        "plain": "binary text", "again": "binary text", "free": "nocase text",
        "trim": "rtrim text", "bare": "binary any"}
    assert "text_rules" not in got["plain", "kit_id"]


def test_counted_numbers_need_a_name_to_be_a_group(tmp_path):
    n = [(i, i) for i in range(1, 301)]
    holes = [(i, i) for i in range(1, 320) if i % 17]
    db = database(tmp_path / "x.sqlite",
                  a=("seq INTEGER, x INTEGER", n), b=("pos INTEGER, y INTEGER", n),
                  c=("serial INTEGER, z INTEGER", holes),
                  d=("turn INTEGER, w INTEGER", holes),
                  trip=("trip_no INTEGER, f REAL", [(i, i / 3) for i, _ in n]),
                  fare=("fare_no INTEGER, trip_no INTEGER", n),
                  stop=("trip_no INTEGER, g REAL", [(i, i / 7) for i, _ in n]))
    result = build(db)
    assert groups(result) == [{"fare.trip_no", "stop.trip_no", "trip.trip_no"}]
    assert links(result) == set()


def test_a_shared_part_of_a_name(tmp_path):
    n = range(1, 301)
    db = database(tmp_path / "x.sqlite",
                  recommendations=("reckey INTEGER, score REAL", [(i, i / 3) for i in n]),
                  articles=("artkey INTEGER, title TEXT", [(i, f"t{i}") for i in n]),
                  superhero=("id INTEGER, pw INTEGER", [(i, 1) for i in n]),
                  views=("reclink INTEGER, hero_id INTEGER, artdays INTEGER, "
                         "zzlink INTEGER",
                         [(1 + i % 290, 1 + i % 280, 1 + i % 30, 1 + i % 299)
                          for i in range(900)]))
    result = build(db)
    found = {x["from"]["columns"][0]: x for x in result.doc["links"]}
    assert links(result) == {("views", "reclink", "recommendations", "reckey"),
                             ("views", "hero_id", "superhero", "id")}
    assert found["reclink"]["why"] == ["part of the name"]
    # 30 days aren't articles: they cover a tenth of them. Nor is a name
    # that says nothing a link: the file says it can't tell.
    assert result.doc["cant_tell"] == [
        {"table": "main.views", "column": "zzlink", "keys_that_fit": 3,
         "why": F.VALUES_ONLY}]
    assert "1 number column may point at a key" in "\n".join(M.summary_lines("x", result))
    # two keys share the part: no guess
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE records AS SELECT reckey AS recnum, score FROM recommendations")
    con.close()
    result = build(db)
    assert "reclink" not in {x["from"]["columns"][0] for x in result.doc["links"]}
    assert "reclink" in {c["column"] for c in result.doc["cant_tell"]}


def test_small_lists_of_labels(tmp_path):
    venues = ["BTS", "NMS", "NYQ", "PCX"]
    db = database(tmp_path / "x.sqlite",
                  venues=("market TEXT, size INTEGER", [(v, 1) for v in venues]),
                  flags=("flag TEXT, size INTEGER", [("Y", 1), ("N", 1), ("U", 1)]),
                  answers=("answer TEXT, size INTEGER", [("yes", 1), ("no", 1)]),
                  levels=("pos INTEGER, size INTEGER", [(i, 1) for i in range(1, 6)]),
                  trades=("listed TEXT, f TEXT, a TEXT, grade INTEGER, odd TEXT",
                          [(venues[i % 4], "YNU"[i % 3], ("yes", "no")[i % 2],
                            1 + i % 5, (venues + ["XXX"])[i % 5]) for i in range(100)]))
    result = build(db)
    assert links(result) == {("trades", "listed", "venues", "market")}
    [link] = result.doc["links"]
    assert link["small_table"] is True and link["kind"] == "no key"
    assert link["why"] == ["values"] and link["measured"]["share"] == 1


def test_a_long_list_of_cant_tell_is_cut(tmp_path):
    rows = [tuple((i * (3 + k)) % 97 + 1 for k in range(9)) for i in range(400)]
    db = database(tmp_path / "x.sqlite",
                  keys=("id INTEGER, t TEXT", [(i, "x") for i in range(1, 101)]),
                  wide=(", ".join(f"m{k} INTEGER" for k in range(9)), rows))
    doc = build(db).doc
    assert len(doc["cant_tell"]) == L.CANT_TELL and doc["cant_tell_more"] == 4


def test_links_go_to_the_largest_of_a_chain(tmp_path):
    codes = [f"AC{i * 37:07d}" for i in range(400)]
    db = database(tmp_path / "x.sqlite",
                  everyone=("handle TEXT, x INTEGER", [(c, 1) for c in codes]),
                  buyers=("alias TEXT, x INTEGER", [(c, 1) for c in codes[:200]]),
                  carts=("who TEXT", [(c,) for c in codes[:100] * 2]))
    assert links(build(db)) == {("buyers", "alias", "everyone", "handle"),
                                ("carts", "who", "everyone", "handle")}


@pytest.mark.parametrize("names,most", [("own", 50_000), ("shared", 1_000_000)])
def test_a_wide_schema_never_holds_its_pairs(monkeypatch, names, most):
    """150 tables of 40 columns have 7 million pairs of a column and a key.
    Few are looked at (each name in every table is the worst case), and only
    one column's are kept at a time."""
    from array import array
    from types import SimpleNamespace as N
    import random
    rnd, cols = random.Random(5), []
    for t in range(150):
        of = f"_{t}" if names == "own" else ""
        named = [f"c{i}x{of}" for i in range(8)] + [f"n{i}{of}" for i in range(8, 40)]
        table = M.Table(
            meta=N(relation=f"main.t{t}", columns=[N(name=n) for n in named]),
            bare=f"t{t}", sql_name="", is_view=False, digest="", families={},
            entry={"declared": {"keys": []}, "measured": {"rows": 60}})
        for i, n in enumerate(named):
            text = i < 8
            col = L.Column(table, n, "text" if text else "number", {
                "distinct": 60 if text else 50, "max_length": 12, "digits": False},
                text, L.core(n))
            if not text:
                col.low, col.high = 0.0, 49.0
            col.sketch = array("q", sorted(rnd.sample(range(10**9), 60)))
            cols.append(col)
    looked, held = [0], [0]

    def counted(name):
        real = getattr(L, name)

        def call(*a):
            looked[0] += 1
            return real(*a)
        monkeypatch.setattr(L, name, call)
    for name in ("names_fit", "_can_be", "_estimate"):
        counted(name)
    others = L._Others(cols, lambda a, b: True)
    used = others.used()
    assert len(used) == 1200
    others.note_hashes()
    for x in cols:
        found = others.of(x)
        held[0] = max(held[0], len(found))
        assert L._sift(x, found, lambda why: 0.95) == []
    assert looked[0] < most and held[0] < 150
    assert sum(map(len, others.holding.values())) < 10 * 1200


def test_many_columns_keep_fewer_hashes_each(tmp_path, monkeypatch):
    """The hashes of all columns together have a limit, and links don't
    change: the database counts them, the hashes only choose which to count."""
    db = database(tmp_path / "x.sqlite",
                  part=("part_code TEXT", [(f"p{i * 7919}",) for i in range(3000)]),
                  used=("what TEXT, n INTEGER",
                        [(f"p{i * 7919}", 1) for i in range(1, 2900)] * 2))
    kept = []
    real = L._Asker.sketch

    def sketch(self, c):
        real(self, c)
        kept.append(len(c.sketch))
    monkeypatch.setattr(L._Asker, "sketch", sketch)
    before = build(db).doc["links"]
    assert max(kept) == 3000
    kept.clear()
    monkeypatch.setattr(L, "ALL_SKETCHES", 3 * 600)
    after = build(db, fresh=True).doc["links"]
    assert max(kept) == 600
    assert [timeless(x) for x in after] == [timeless(x) for x in before] != []


def test_text_digits_join_numbers(tmp_path):
    db = database(tmp_path / "x.sqlite",
                  sites=("site_id INTEGER, a TEXT", [(i * 3, "a") for i in range(1, 41)]),
                  logs=("site_id TEXT", [(str(3 * (1 + i % 40)),) for i in range(100)]))
    assert links(build(db)) == {("logs", "site_id", "sites", "site_id")}


# -- things that go wrong -----------------------------------------------------------------

def failing(when, error):
    """An adapter whose queries fail when `when(sql)`."""
    class Failing(SQLiteAdapter):
        def execute_readonly(self, sql, **kw):
            if when(sql):
                raise error
            return super().execute_readonly(sql, **kw)
    return Failing


def test_a_table_dropped_after_the_catalog_was_read(shop_db):
    result = build(shop_db, failing(
        lambda sql: 'COUNT(*) FROM "main"."stores"' in sql,
        errors.QueryFailed("x", code="1146")))
    assert result.doc["tables"]["main.stores"]["not_measured"] == {
        "reason": "query failed", "code": "1146"}
    assert result.doc["tables"]["main.orders"]["measured"]["rows"] == 1000
    # the next run tries it again, and only it
    again = build(shop_db)
    assert again.doc["tables"]["main.stores"]["measured"]["rows"] == 40
    assert again.reused == 13
    check_shop(again.doc, "main")


def test_a_timeout_is_recorded_and_the_rest_goes_on(shop_db):
    result = build(shop_db, failing(
        lambda sql: 'COUNT(DISTINCT "total")' in sql or sql.startswith("WITH")
        and '"visits"' in sql, errors.QueryTimeout("x", code="3024")))
    assert column(result, "orders", "total") == {
        "not_measured": {"reason": "timed out", "code": "3024"}}
    assert column(result, "orders", "status")["distinct"] == 4
    assert {(m["what"], *m["columns"], m["to"][5:]) for m in result.doc["not_checked"]
            if m["table"] == "main.visits"} == {("link", "customer_id", "customers")}


@pytest.mark.parametrize("n", range(1, 121, 8))
def test_no_single_query_has_to_work(shop_db, n):
    count = iter(range(200))
    doc = build(shop_db, failing(lambda sql: next(count) == n,
                                 errors.QueryFailed("x", code="1")), fresh=True).doc
    assert len(doc["tables"]) == 15


def test_a_table_that_keeps_timing_out_is_left(shop_db):
    asked = []
    result = build(shop_db, failing(
        lambda sql: '"main"."orders"' in sql and "DISTINCT" in sql
        and (asked.append(sql) or True), errors.QueryTimeout("x")))
    why = [c["not_measured"]["reason"] for c in
           result.doc["tables"]["main.orders"]["measured"]["columns"].values()]
    assert why == ["timed out"] * 2 + ["skipped after timeouts"] * 6
    assert len(asked) == 1 + M.GIVE_UP_AFTER - 1
    # ... and the file, the summary and `facts status` all say so.
    assert result.doc["missing"] == {"tables": {}, "other": 8}
    assert M.summary(result)["not_checked"] == 8
    assert "missing      8 smaller things (listed in the file)" in "\n".join(
        M.summary_lines("x", result))
    status = "\n".join(F.status_lines("x", F.Store(target(shop_db).id)))
    assert "build     finished, with 8 things not measured" in status


def test_a_lost_connection_is_opened_again_once(shop_db):
    opened, state = [], {"left": 1}

    class Flaky(SQLiteAdapter):
        def __init__(self, *a, **k):
            opened.append(1)
            super().__init__(*a, **k)

        def execute_readonly(self, sql, **kw):
            if state["left"] and "products" in sql:
                state["left"] -= 1
                raise errors.AdapterError("the connection is closed")
            return super().execute_readonly(sql, **kw)
    check_shop(build(shop_db, Flaky).doc, "main")
    assert len(opened) == 2
    state["left"] = 99
    with pytest.raises(M.Stopped, match="closed"):
        build(shop_db, Flaky, fresh=True)


def test_a_table_with_no_readable_columns(shop_db):
    import dataclasses

    class Blind(SQLiteAdapter):
        def introspect_schema(self, **kw):
            return [dataclasses.replace(m, columns=()) if m.relation == "main.plans"
                    else m for m in super().introspect_schema(**kw)]
    result = build(shop_db, Blind)
    assert result.doc["tables"]["main.plans"]["not_measured"] == {
        "reason": "no readable columns"}


# -- the same file every time ------------------------------------------------------------

def test_two_builds_agree_and_values_change_nothing_else(shop_db):
    one = timeless(build(shop_db, fresh=True).doc)
    assert timeless(build(shop_db, fresh=True).doc) == one
    bare = timeless(build(shop_db, fresh=True, values=False).doc)
    F.strip_values(one)
    for doc in (one, bare):
        doc.pop("read")     # the lists took queries of their own
        for t in doc["tables"].values():
            t.pop("read", None)
            for c in (t.get("measured") or {}).get("columns", {}).values():
                if c.get("personal", "").startswith("its values"):
                    del c["personal"]     # only a list shows that
    assert bare == one


def stopped_after(n):
    count = iter(range(n))

    class Stops(SQLiteAdapter):
        def execute_readonly(self, sql, **kw):
            if next(count, None) is None:
                raise KeyboardInterrupt
            return super().execute_readonly(sql, **kw)
    return Stops


def test_a_stopped_build_goes_on_to_the_same_file(shop_db):
    whole = build(shop_db)
    total = whole.ran["queries"]
    for n in (0, 3, 20, 45, 70, 90, 100, total - 1):
        with pytest.raises(KeyboardInterrupt):
            build(shop_db, stopped_after(n), fresh=True)
        store = F.Store(target(shop_db).id)
        done = [p["name"] for p in store.pieces() if p["piece"] == "table"]
        asked = []
        rest = build(shop_db, failing(
            lambda sql: asked.append(sql), None))
        assert timeless(rest.doc) == timeless(whole.doc), n
        assert rest.reused == len(done)
        for name in done:
            assert not [s for s in asked if "COUNT(DISTINCT" in s
                        and not s.startswith("WITH") and f'"{name[5:]}"' in s]
        assert not os.path.exists(store.path(F.PROGRESS))


def test_a_killed_process_leaves_a_build_that_goes_on(shop_db, isolated_home):
    """Killed for real, while the lock is held and a line may be half
    written."""
    code = f"""
import os, sys
sys.path[:0] = [{SRC!r}, {str(Path(__file__).parent)!r}]
from pathlib import Path
import test_facts_measure as T
class Dies(T.SQLiteAdapter):
    n = 0
    def execute_readonly(self, sql, **kw):
        Dies.n += 1
        if Dies.n == 60:
            os._exit(9)
        return super().execute_readonly(sql, **kw)
T.build(Path({str(shop_db)!r}), Dies)
"""
    proc = subprocess.run([sys.executable, "-c", code], timeout=60,
                          capture_output=True, text=True)
    assert proc.returncode == 9, proc.stderr
    store = F.Store(target(shop_db).id)
    assert store.pieces() and not store.facts()
    with open(store.path(F.PROGRESS), "a", encoding="utf-8") as handle:
        handle.write('{"piece": "table", "na')
    rest = build(shop_db)
    assert rest.reused and not rest.unchanged
    check_shop(rest.doc, "main")


def test_running_it_again_only_counts_the_rows(shop_db):
    first = build(shop_db)
    before = Path(first.path).read_bytes()
    again = build(shop_db, failing(lambda sql: "SELECT COUNT(*) FROM \"main\"" not in sql,
                                   AssertionError("read")))
    assert again.unchanged and again.ran["queries"] == 14 and again.changed == 0
    assert Path(first.path).read_bytes() == before
    # a count that fails leaves the earlier facts
    again = build(shop_db, failing(lambda sql: '"stores"' in sql,
                                   errors.QueryTimeout("x")))
    assert again.unchanged and Path(first.path).read_bytes() == before


def test_tables_with_new_rows_are_measured_again(tmp_path, capsys):
    db = S.sqlite(tmp_path / "shop.sqlite")
    build(db)
    con = sqlite3.connect(db)
    con.execute("INSERT INTO stores VALUES (9999, 'S999', 'Region 9')")
    con.commit()
    con.close()
    said = []
    result = build(db, say=said.append)
    assert (result.reused, result.changed) == (13, 1)
    assert "main.stores: the number of rows changed, so it is measured again" in said
    assert 9999 in column(result, "stores", "store_no")["values"]
    assert "1 table measured again (rows changed)" in "\n".join(
        M.summary_lines("x", result))
    lines = F.status_lines("x", F.Store(target(db).id))
    assert any("rows added since aren't in them" in x for x in lines)


def test_a_changed_table_is_measured_again(tmp_path):
    db = S.sqlite(tmp_path / "shop.sqlite")
    build(db)
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE stores ADD COLUMN manager INTEGER")
    con.close()
    result = build(db)
    assert result.reused == 13 and "manager" in result.doc["tables"][
        "main.stores"]["measured"]["columns"]
    assert links(result) == SHOP_LINKS


def test_the_budget_is_counted_and_what_is_left_is_listed(shop_db, monkeypatch):
    monkeypatch.setattr(M, "MAX_ROWS", 30_000)
    one, two = build(shop_db, fresh=True), build(shop_db, fresh=True)
    assert timeless(one.doc) == timeless(two.doc)
    read = one.doc["read"]
    rows = sum(len(rows) for _cols, rows in S.tables().values())   # counting them
    assert rows < read["rows"] <= 30_000 + rows
    left = [n for n, t in one.doc["tables"].items()
            if t.get("not_measured") == {"reason": "row limit"}]
    assert "main.order_items" in left and "main.refunds" not in left
    assert M.summary(one)["tables_not_measured"] == {"row limit": len(left)}
    # a stopped build ends at the same point
    with pytest.raises(KeyboardInterrupt):
        build(shop_db, stopped_after(30), fresh=True)
    assert timeless(build(shop_db).doc) == timeless(one.doc)


def test_no_links_left_to_look_for_is_said(shop_db, monkeypatch):
    monkeypatch.setattr(M, "MAX_QUERIES", 95)
    monkeypatch.setattr(M, "TABLE_SHARE", 1.0)
    missed = build(shop_db).doc["not_checked"]
    assert [m for m in missed if m["what"] == "links" and m["reason"] == "query limit"]


def many_tables(path: Path, n: int) -> Path:
    """`n` tables of one shape, so there is far more to compare than the
    limits below allow, one named link each, and one declared."""
    rows = [(i, 900 + i * 13 % 1000, i % 40, f"t{i % 30}") for i in range(1, 61)]
    made = {f"part{chr(97 + i // 26)}{chr(97 + i % 26)}": rows for i in range(n)}
    path = database(path, "CREATE TABLE last (id INTEGER, up INTEGER REFERENCES "
                          "partaa (id))", "INSERT INTO last VALUES (1, 1), (2, 2)")
    con = sqlite3.connect(path)
    for t in made:
        con.execute(f"CREATE TABLE {t} (id INTEGER, {t}_spot INTEGER, "
                    f"partaa_id INTEGER, tag TEXT)")
        con.executemany(f"INSERT INTO {t} VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    return path


def test_the_limit_leaves_queries_for_the_surest_links(tmp_path, monkeypatch):
    db = many_tables(tmp_path / "x.sqlite", 30)
    monkeypatch.setattr(M, "MAX_QUERIES", 300)
    result = build(db)
    got, read = links(result), result.doc["read"]["queries"]
    assert ("last", "up", "partaa", "id") in got
    by_name = {x for x in got if x[1] == "partaa_id" and x[2:] == ("partaa", "id")}
    assert len(by_name) == 29 and read <= 300 + 31   # and one count a table
    # ... and it says in words that the rest wasn't looked at.
    left = M.summary(result)["links_not_compared"]
    assert left > 0
    said = "\n".join(M.summary_lines("x", result))
    words = (f"not all looked for: the limit on queries was reached with {left:,} pairs "
             "of columns still to compare")
    assert words in said
    assert (f"{left:,} pairs of columns not compared (the limit on queries was "
            "reached)") in said
    assert words in "\n".join(F.status_lines("x", F.Store(target(db).id)))
    unseen = {(m["table"], *m["columns"]) for m in result.doc["not_checked"]
              if m["what"] == "links"}
    assert unseen and not unseen & {(c["table"], c["column"])
                                    for c in result.doc["cant_tell"]}
    # A build stopped in the middle of that ends the same.
    for stop in (150, 255, 285):
        with pytest.raises(KeyboardInterrupt):
            build(db, stopped_after(stop), fresh=True)
        assert timeless(build(db).doc) == timeless(result.doc)
    # Without the limit nothing is left, and nothing is said.
    monkeypatch.setattr(M, "MAX_QUERIES", 50_000)
    whole = build(db)
    assert got <= links(whole) and "not all looked for" not in "\n".join(
        M.summary_lines("x", whole))


def test_every_best_name_comes_before_any_second_guess(tmp_path, monkeypatch):
    """Each `mark` fits ten keys by its values. Trying them table by table
    would leave nothing for the names of the later tables."""
    parts = {f"part{chr(97 + i)}": (
        f"part{chr(97 + i)}_code INTEGER, home_id INTEGER, mark INTEGER",
        [(1000 + 17 * n if n < 60 else 5000 + 17 * n + 2000 * i, 7000 + 13 * (n % 40),
          1000 + 17 * (n % 50)) for n in range(70)]) for i in range(10)}
    db = database(tmp_path / "x.sqlite", **parts, homes=(
        "id INTEGER, label TEXT", [(7000 + 13 * n, f"h{n}") for n in range(50)]))
    whole = build(db)
    named = {(p, "home_id", "homes", "id") for p in parts}
    assert named <= links(whole)
    asked: list[str] = []
    build(db, failing(asked.append, None), fresh=True)
    joins = [s for s in asked if '"mark"' in s and '"home_id"' not in s
             and s.count("SELECT") > 2]
    assert len(joins) > 60
    monkeypatch.setattr(M, "MAX_QUERIES", whole.doc["read"]["queries"] - 60)
    short = build(db)
    assert F.limited(short.doc) and named <= links(short)


def test_the_run_after_a_limit_goes_on(tmp_path, shop_db, monkeypatch):
    def same(doc):
        return {k: v for k, v in timeless(doc).items() if k in (
            "tables", "links", "groups", "near_copies", "cant_tell")}
    for db, what, limits in (
            (shop_db, "MAX_ROWS", (25_000, 40_000)),
            (many_tables(tmp_path / "x.sqlite", 12), "MAX_QUERIES", (60, 90, 130))):
        whole, most = build(db, fresh=True), 0
        for limit in limits:
            monkeypatch.setattr(M, what, limit)
            result, runs = build(db, fresh=True), 1
            assert F.limited(result.doc)
            assert F.GO_ON in "\n".join(M.summary_lines("x", result))
            said = "\n".join(F.status_lines("x", F.Store(target(db).id)))
            assert F.GO_ON in said and "not finished" not in said
            while F.limited(result.doc):
                done = {n for n, t in result.doc["tables"].items() if "measured" in t}
                found = links(result) if len(done) == len(whole.doc["tables"]) else set()
                if runs == 2:       # stopped on the way, it ends the same
                    stored = {n: Path(F.Store(target(db).id).path(n)).read_bytes()
                              for n in F.Store(target(db).id).files()[0]
                              if n.endswith((".json", ".jsonl"))}
                    once = build(db)
                    for name, data in stored.items():
                        Path(F.Store(target(db).id).path(name)).write_bytes(data)
                    if F.PROGRESS not in stored:
                        F.Store(target(db).id).remove(F.PROGRESS)
                    with pytest.raises(KeyboardInterrupt):
                        build(db, stopped_after(25))
                    result = build(db)
                    assert timeless(result.doc) == timeless(once.doc)
                else:
                    result = build(db)
                runs += 1
                assert runs < 20
                assert done <= {n for n, t in result.doc["tables"].items()
                                if "measured" in t}          # nothing is forgotten
                assert found <= links(result)
            most = max(most, runs)
            assert same(result.doc) == same(whole.doc)
            assert build(db).unchanged
            monkeypatch.undo()
        assert most > 3             # and the tables were cut too, not only the links


def coded(path: Path, more: int, **tables) -> Path:
    """Four lists of codes, each `more` longer than the one before, and a
    column that only counts."""
    return database(path, **tables, **{
        f"t{chr(97 + t)}": ("title TEXT, code INTEGER, place INTEGER", [
            (f"l{t}-{i}", 1000 + (i * i * 7 + i * 3) % 9973, 10 * (i + 1))
            for i in range(40 + more * t)]) for t in range(4)})


def test_what_a_limit_left_is_never_called_a_choice(tmp_path, monkeypatch):
    db = coded(tmp_path / "x.sqlite", 10, sales=(
        "id INTEGER, code INTEGER",
        [(i, 1000 + (i % 40) * (i % 40 * 7 + 3) % 9973) for i in range(300)]))
    whole, without = build(db), 0
    assert F.left_out(whole.doc) == 0 and len(links(whole)) == 4
    for limit in range(6, whole.doc["read"]["queries"], 4):
        monkeypatch.setattr(M, "MAX_QUERIES", limit)
        result = build(db, fresh=True)
        while F.limited(result.doc) and not result.stuck:
            result = build(db)
        assert F.left_out(result.doc) == 0
        if links(result) != links(whole):
            without += 1
            assert F.missing_text(result.doc)[1], limit
            assert any(m["reason"] == F.TOO_LARGE for m in result.doc["not_checked"])
    assert without


def test_a_declared_link_is_measured_once_whatever_the_limit_hit(tmp_path, monkeypatch):
    """Also when only the look at which columns count was cut short."""
    db = database(
        tmp_path / "x.sqlite",
        **{f"t{n}": ("day DATE, place INTEGER",
                     [("2024-01-01", 10 * (i + 1)) for i in range(n)])
           for n in (30, 33, 36, 39)},
        homes=("home TEXT PRIMARY KEY", [(f"h{i}",) for i in range(50)]),
        people=("home TEXT REFERENCES homes(home)",
                [(f"h{i % 50}",) for i in range(200)]))
    queries, went_on = build(db).doc["read"]["queries"], 0
    for limit in range(20, queries):
        monkeypatch.setattr(M, "MAX_QUERIES", limit)
        first = build(db, fresh=True)
        if not F.limited(first.doc) or F.limited({"tables": first.doc["tables"]}):
            continue                # else the links are worked out again
        asked: list[str] = []
        build(db, failing(asked.append, None))
        assert not [q for q in asked if "JOIN" in q and '"people"' in q
                    and '"homes"' in q], limit
        went_on += 1
    assert went_on > 4


def test_a_run_that_adds_nothing_says_so(tmp_path, monkeypatch):
    """Not "run the same command again", run after run."""
    db = coded(tmp_path / "x.sqlite", 0)
    whole, stuck = build(db), 0

    def said(result):
        status = F.status_lines("x", F.Store(target(db).id))
        return "\n".join(M.summary_lines("x", result)), "\n".join(status)
    for limit in (6, 12, 18, 24, 40):
        monkeypatch.setattr(M, "MAX_QUERIES", limit)
        result = build(db, fresh=True)
        assert not result.stuck         # the next run may go on
        while F.limited(result.doc) and not result.stuck:
            assert all(F.GO_ON in text for text in said(result))
            before = timeless(result.doc)
            result = build(db)
            assert result.stuck == (F.limited(result.doc) and before == {
                **timeless(result.doc), "read": before["read"]})
        if not result.stuck:
            continue
        stuck += 1
        assert M.summary(result)["added_nothing"]
        assert all(F.ADDED_NOTHING in text and F.GO_ON not in text
                   for text in said(result))
        same = timeless(result.doc)
        for _run in range(3):           # and it is true
            again = build(db)
            assert again.stuck and timeless(again.doc) == same
    assert stuck == 3
    monkeypatch.undo()
    result = build(db)
    assert links(result) == links(whole) and not result.stuck
    assert F.ADDED_NOTHING not in "".join(said(result))


def ends_the_same(db: Path, whole, what: str, limit: int, monkeypatch) -> list:
    """Run until no limit is left; the same facts as `whole`. Every run."""
    def same(doc):
        return {k: v for k, v in timeless(doc).items() if k not in (
            "read", "digests", "links_digest")}
    monkeypatch.setattr(M, what, limit)
    runs = [build(db, fresh=True)]
    while F.limited(runs[-1].doc):
        runs.append(build(db))
        assert len(runs) < 40, (what, limit)
    monkeypatch.undo()
    last, all_of_it = same(runs[-1].doc), same(whole.doc)
    # A run that a limit stops while it reads columns to compare, with all its
    # links found, has no share for the rest: fewer, never others.
    some, every = last.pop("same_names"), all_of_it.pop("same_names")
    assert all(s in every for s in some), (what, limit)
    assert last == all_of_it, (what, limit)
    return runs


def test_any_limit_ends_at_the_same_facts(tmp_path, monkeypatch):
    """Also one that comes before it's known which columns only count."""
    def team(i):
        return 50 + (i * i * 7 + i * 3) % 9973
    db = database(
        tmp_path / "x.sqlite",
        **{t: ("note TEXT, team INTEGER", [(f"n{i % 4}", team(i)) for i in range(n)])
           for t, n in (("aa", 40), ("bb", 70), ("cc", 90))},
        dd=("id INTEGER, aa_team INTEGER, cust_ref TEXT",
            [(i, team(i % 30), f"C{i % 33:03d}") for i in range(50)]),
        custs=("ref TEXT, n INTEGER", [(f"C{i:03d}", i % 3) for i in range(40)]))
    whole, unsettled = build(db), 0
    assert len(links(whole)) == 7
    for what, limits in (("MAX_QUERIES", range(20, 40)),
                         ("MAX_ROWS", range(950, 2_700, 150))):
        for limit in limits:
            first, *_ = ends_the_same(db, whole, what, limit, monkeypatch)
            unsettled += any(m["what"] == "links" and m["columns"] == ["team"]
                             and "count" not in m for m in first.doc["not_checked"])
    assert unsettled > 5


@pytest.mark.parametrize("sizes, queries, rows", [
    ((400, 400, 40, 90, 300, 300, 300), (25, 55), (8_800, 11_720)),
    ((40, 40, 40, 90, 50, 300, 300), (25, 43), (3_055, 5_232)),
    ((70, 90, 40, 400, 300, 50, 50), (43,), ()),
    ((90, 70, 400, 40, 50, 50, 300), (43,), (5_325,))])
def test_a_limit_before_the_keys_are_known_keeps_no_link_of_that_run(
        tmp_path, monkeypatch, sizes, queries, rows):
    """Short and full lists of the same things, and columns that point at
    them: what the first run can't see yet changes which it picks."""
    def team(i):
        return 50 + (i * i * 7 + i * 3) % 9973
    db = database(
        tmp_path / "x.sqlite",
        **{t: ("note TEXT, team INTEGER", [(f"n{i % 4}", team(i)) for i in range(n)])
           for t, n in zip(("aa", "bb", "cc", "dd"), sizes)},
        **{t: (f"id INTEGER, {x}_team INTEGER, cust_ref TEXT, team INTEGER",
               [(i, team(i % 30), f"C{i % 33:03d}", team(i % 37)) for i in range(n)])
           for t, x, n in zip(("ee", "mm", "zz"), ("aa", "bb", "cc"), sizes[4:])},
        custs=("ref TEXT, n INTEGER", [(f"C{i:03d}", i % 3) for i in range(40)]))
    whole = build(db)
    assert len(whole.doc["groups"]) == (len(set(sizes[:4])) < 4)
    for group in whole.doc["groups"]:
        # One link to it is enough: its columns hold the same values.
        inside = {m["table"].removeprefix("main.") for m in group["columns"]}
        into = [(a, b) for a, b, c, _d in links(whole) if c in inside]
        assert len(into) == len(set(into)) > 4
    for what, limits in (("MAX_QUERIES", queries), ("MAX_ROWS", rows)):
        for limit in limits:
            ends_the_same(db, whole, what, limit, monkeypatch)


@pytest.mark.parametrize("seed", [20, 28, 52, 98, 134, 191, 340, 347])
def test_random_limits_end_at_the_same_facts(tmp_path, monkeypatch, seed):
    rng, path = random.Random(seed), tmp_path / "x.sqlite"
    con = sqlite3.connect(path)
    for name, (cols, rows) in R.tables(seed, mixed=False).items():
        name = f'"{name}"'
        con.execute(f"CREATE TABLE {name} (" + ", ".join(
            '"' + c.replace('"', '""') + f'" {kind}' for c, kind in cols) + ")")
        if rows:
            con.executemany(f"INSERT INTO {name} VALUES "
                            f"({', '.join('?' * len(cols))})", rows)
    con.commit()
    con.close()
    whole = build(path)
    what = rng.choice(("MAX_QUERIES", "MAX_ROWS"))
    least, unit = (40, "queries") if what == "MAX_QUERIES" else (2500, "rows")
    limit = max(least, int(whole.doc["read"][unit] * rng.uniform(.2, .9)))
    assert len(ends_the_same(path, whole, what, limit, monkeypatch)) > 1


def test_what_was_compared_isnt_again_and_whats_left_is_counted_once(tmp_path,
                                                                     monkeypatch):
    """Ten keys fit each `mark`, eight are tried: the rest is left out, once."""
    parts = {f"part{chr(97 + i)}": (
        f"part{chr(97 + i)}_code INTEGER, mark INTEGER",
        [(1000 + 17 * n if n < 60 else 5000 + 17 * n + 2000 * i, 1000 + 17 * (n % 50))
         for n in range(70)]) for i in range(10)}
    db = database(tmp_path / "x.sqlite", **parts)
    whole = build(db)
    left = F.left_out(whole.doc)
    assert left and "left out" in "\n".join(M.summary_lines("x", whole))
    assert M.summary(whole)["not_checked"] == 0
    monkeypatch.setattr(M, "MAX_QUERIES", whole.doc["read"]["queries"] // 4)
    asked: list[str] = []
    result, runs = build(db, failing(asked.append, None), fresh=True), 1
    while F.limited(result.doc):
        result, runs = build(db, failing(asked.append, None)), runs + 1
        assert runs < 40
    assert runs > 4 and links(result) == links(whole)
    missed = [(m["table"], *m["columns"]) for m in result.doc["not_checked"]]
    assert len(missed) == len(set(missed)) and F.left_out(result.doc) <= left
    # Twice: a limit can come in the middle of a pair.
    pairs = [s for s in asked if s.startswith("WITH x")]
    assert len(set(pairs)) > 60 and max(pairs.count(s) for s in set(pairs)) <= 2


def test_tables_names_the_one_to_go_on_with(tmp_path, monkeypatch):
    rows = [(n, n % 7) for n in range(2_000)]
    db = database(tmp_path / "x.sqlite", **{
        t: ("id INTEGER, kind INTEGER", rows) for t in ("a", "b", "c", "d")},
        huge=("id INTEGER, kind INTEGER", rows * 10))
    monkeypatch.setattr(M, "MAX_ROWS", 20_000)
    first = build(db)
    why = {n: t["not_measured"]["reason"] for n, t in first.doc["tables"].items()
           if "measured" not in t}
    assert why["main.d"] == "row limit" and why["main.huge"] == F.TOO_LARGE
    assert "the limit on rows read was reached" in "\n".join(
        M.summary_lines("x", first)) and first.ran["queries"] < 60
    then = build(db, wanted=["d"])
    assert "measured" in then.doc["tables"]["main.d"]
    assert "measured" in then.doc["tables"]["main.a"]


def test_a_table_cut_in_the_middle_is_finished_by_the_next_run(tmp_path, monkeypatch):
    def rows(n):
        return [(i, i % 7, i % 5, i % 3) for i in range(n)]
    db = database(tmp_path / "x.sqlite",
                  a=("id INTEGER, p INTEGER, q INTEGER, r INTEGER", rows(1_000)),
                  b=("id INTEGER, p INTEGER, q INTEGER, r INTEGER", rows(1_100)),
                  c=("id INTEGER, p INTEGER, q INTEGER, r INTEGER", rows(3_000)))
    monkeypatch.setattr(M, "MAX_ROWS", 12_000)
    first = build(db)
    assert [m for m in first.doc["not_checked"] if m["what"] == "columns"]
    assert F.limited(first.doc)
    runs = 1
    result = first
    while F.limited(result.doc):
        result, runs = build(db), runs + 1
        assert runs < 8
    # c takes more than one run may read: what isn't there says so.
    late = [m for m in result.doc["not_checked"] if m["what"] == "columns"]
    assert late and {(m["table"], m["reason"]) for m in late} == {
        ("main.c", F.TOO_LARGE)}
    assert column(result, "b", "r")["values"] == [0, 1, 2]
    assert build(db).unchanged


def test_fresh_for_some_tables_keeps_the_others(shop_db):
    whole = build(shop_db, fresh=True)
    asked = []
    some = build(shop_db, failing(lambda sql: asked.append(sql), None),
                 wanted=["orders"], fresh=True)
    assert some.reused == 13
    assert {**timeless(some.doc), "read": 0} == {**timeless(whole.doc), "read": 0}
    assert [s for s in asked if 'COUNT(DISTINCT "order_id")' in s]
    with pytest.raises(KeyboardInterrupt):
        build(shop_db, stopped_after(1), wanted=["orders"], fresh=True)
    assert build(shop_db).reused == 13      # orders is still to be done again
    assert build(shop_db).unchanged


def test_a_stopped_fresh_build_isnt_forgotten(shop_db):
    """A run for one table in between leaves the others still to do."""
    build(shop_db)
    with pytest.raises(KeyboardInterrupt):
        build(shop_db, stopped_after(40), fresh=True)
    done = {p["name"] for p in F.Store(target(shop_db).id).pieces()}
    assert 0 < len(done) < 14
    build(shop_db, wanted=["visits"])
    asked = []
    last = build(shop_db, failing(lambda sql: asked.append(sql), None))
    assert last.reused == len(done | {"main.visits"})
    assert build(shop_db).unchanged


def test_two_builds_at_once(shop_db, proj, capsys):
    connections = {"shop": {"kind": "sqlite", "path": "data/shop.sqlite"}}
    with F.Store(F.resolve(str(proj), "shop", connections).id).lock():
        code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2 and out == "" and "is measuring this database now" in err
    assert not (proj / "contracts").exists()


def test_only_some_tables(shop_db):
    result = build(shop_db, wanted=["orders", "MAIN.Customers"])
    entries = result.doc["tables"]
    assert links(result) == {("orders", "customer_id", "customers", "id")}
    assert entries["main.visits"]["not_measured"] == {"reason": "not asked for"}
    assert entries["main.visits"]["declared"]["columns"]
    more = build(shop_db, wanted=["stores"])     # adds to what is there
    assert more.reused == 2 and len(links(more)) == 2
    check_shop(build(shop_db).doc, "main")


# -- the command, and where values go ------------------------------------------------------

@pytest.fixture
def proj(tmp_path, monkeypatch, shop_db):
    import shutil
    root = S.project(tmp_path / "proj")
    (root / "data").mkdir()
    shutil.copy(shop_db, root / "data/shop.sqlite")
    monkeypatch.chdir(root)
    return root


def run(capsys, *argv) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    got = capsys.readouterr()
    return code, got.out, got.err


def files_holding(folder: Path, words) -> set[str]:
    found = set()
    for at, _dirs, names in os.walk(folder):
        for name in names:
            path = Path(at) / name
            if path.name != "shop.sqlite" and any(
                    w.encode() in path.read_bytes() for w in words):
                found.add(path.name)
    return found


def every_command(capsys, root: Path) -> list[tuple[str, str]]:
    """(stdout of commands that aren't about values, stderr) of them all."""
    (root / "q.sql").write_text("SELECT status, COUNT(*) AS n FROM orders "
                                "GROUP BY status\n", encoding="utf-8")
    out = []
    for argv in (["facts", "status"], ["facts", "status", "--connection", "shop"],
                 ["context"], ["context", "--json"], ["detect", "q.sql"],
                 ["review"], ["verify", "--schema"],
                 ["contract", "validate"], ["init"],
                 ["verify", "--query", "q.sql", "--json"],
                 ["init", "--from-db", "shop"],
                 ["init", "--from-db", "shop", "--measure", "--json"]):
        _code, stdout, stderr = run(capsys, *argv)
        out.append((stdout, stderr))
    # it prints the query's own rows on stdout: its stderr counts here
    _code, _rows, stderr = run(capsys, "verify", "--query", "q.sql")
    return out + [("", stderr)]


def test_values_are_in_the_facts_file_and_nowhere_else(proj, capsys, isolated_home):
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 0
    printed = [(out, err), *every_command(capsys, proj)]
    for stdout, stderr in printed:
        for secret in S.SECRETS + (S.LONG[:40],):
            assert secret not in stdout and secret not in stderr
    assert files_holding(proj, S.SECRETS) == set()
    assert files_holding(isolated_home, S.LISTED) == {"facts.json"}
    assert files_holding(isolated_home, S.PRIVATE) == set()
    # smallest and largest are values too
    assert files_holding(proj, ["2025-12-28"]) == set()


def test_no_values_is_remembered_and_removes_them(proj, capsys, isolated_home):
    base = ["init", "--from-db", "shop", "--measure"]
    run(capsys, *base)
    assert files_holding(isolated_home, S.LISTED)
    code, out, err = run(capsys, *base, "--no-values")
    assert code == 0 and "removed the values stored before" in err
    assert "none in the file (--no-values)" in out
    assert files_holding(isolated_home, S.SECRETS + (S.LONG[:40], "2025-12-28")) == set()
    code, out, err = run(capsys, *base, "--fresh")
    assert "they were turned off for this database before" in err
    for stdout, stderr in every_command(capsys, proj):
        assert not any(s in stdout + stderr for s in S.SECRETS)
    assert files_holding(isolated_home, S.SECRETS) == set()
    code, out, err = run(capsys, "facts", "status", "--connection", "shop")
    assert "none stored (--no-values)" in out
    code, out, err = run(capsys, *base, "--values")
    assert code == 0 and "chosen" not in err
    assert files_holding(isolated_home, S.LISTED) == {"facts.json"}


def config(text: str) -> None:
    path = Path(settings.user_config_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


ALL_VALUES = S.SECRETS + (S.LONG[:40], "2025-12-28")


def test_the_persons_config_turns_values_off_for_every_database(
        proj, capsys, isolated_home):
    base = ["init", "--from-db", "shop", "--measure"]
    run(capsys, *base)
    assert files_holding(isolated_home, S.LISTED)
    config("facts_values: false\n")
    off = f"facts_values: false in {settings.user_config_label()}"
    before = {p: p.read_bytes() for p in Path(F.stores()[0].folder).iterdir()}
    code, out, err = run(capsys, *base, "--values")
    assert (code, out) == (2, "") and f"--values can't be used: {off}" in err
    assert {p: p.read_bytes() for p in Path(F.stores()[0].folder).iterdir()} == before

    code, out, err = run(capsys, *base)
    assert code == 0 and f"no values stored: {off}" in err
    assert err.count(off) == 1 and "removed the values stored before" in err
    assert f"  values       none in the file ({off})\n" in out
    assert files_holding(isolated_home, ALL_VALUES) == set()
    doc = F.stores()[0].facts()
    assert doc["values"] is False and doc["tables"]["main.orders"]["measured"]["rows"]
    code, out, _err = run(capsys, *base, "--json", "--fresh")
    assert json.loads(out)["facts"]["values"]["off"] == off
    assert files_holding(isolated_home, ALL_VALUES) == set()
    for stdout, stderr in every_command(capsys, proj):
        assert not any(v in stdout + stderr for v in S.SECRETS)

    # Not remembered for the database: without the line, values are back.
    config("rules: {}\n")
    code, out, err = run(capsys, *base)
    assert code == 0 and "turned off" not in err and "in the file: the list" in out
    assert files_holding(isolated_home, S.LISTED) == {"facts.json"}
    # A choice for this database still is.
    config("facts_values: false\n")
    run(capsys, *base, "--no-values")
    config("")
    _code, out, err = run(capsys, *base)
    assert "were turned off for this database before" in err
    assert files_holding(isolated_home, ALL_VALUES) == set()


@pytest.mark.parametrize("broken", ["database", "contract", "config"])
def test_values_turned_off_for_all_go_before_anything_can_fail(
        proj, capsys, isolated_home, broken):
    base = ["init", "--from-db", "shop", "--measure"]
    run(capsys, *base)
    if broken == "database":
        (proj / "data/shop.sqlite").write_bytes(b"not a database, at all")
    elif broken == "contract":
        (proj / "contracts/bad.yaml").write_text("pii: [", encoding="utf-8")
    config("facts_values: [" if broken == "config" else "facts_values: false")
    code, _out, err = run(capsys, *base)
    assert code == (0 if broken == "config" else 2)
    assert "removed the values stored before" in err
    assert files_holding(isolated_home, ALL_VALUES) == set()


def test_the_build_itself_obeys_the_persons_config(shop_db, monkeypatch, isolated_home):
    """Without the command in front of it."""
    build(shop_db)
    assert files_holding(isolated_home, S.LISTED)
    (folder,) = [Path(s.folder) for s in F.stores()]
    before = {p: p.read_bytes() for p in folder.iterdir()}
    config("facts_values: false\n")
    with pytest.raises(F.FactsError, match="--values can't be used"):
        build(shop_db, values=True)
    assert {p: p.read_bytes() for p in folder.iterdir()} == before

    def down():
        raise errors.AdapterError("can't connect")
    with pytest.raises(errors.AdapterError):        # they go before it connects
        M.build(target(shop_db), down)
    assert files_holding(isolated_home, ALL_VALUES) == set()
    asked = []
    real = M.measure_table
    monkeypatch.setattr(M, "measure_table", lambda *a: asked.append(a[4]) or real(*a))
    build(shop_db, fresh=True)
    assert asked and not any(asked)                 # no list is even read


def test_values_turned_off_during_a_build_arent_stored(shop_db, isolated_home):
    """A build can run for hours."""
    def say(line: str) -> None:
        if line.startswith("[3/"):
            config("facts_values: false\n")
    result = build(shop_db, say=say)
    assert result.doc["values"] is False
    assert files_holding(isolated_home, ALL_VALUES) == set()
    assert M.summary(result)["values"]["off"].startswith("facts_values: false in ")


def test_the_command_says_what_it_stored(proj, capsys, isolated_home):
    (proj / "contracts").mkdir(exist_ok=True)
    (proj / "contracts/stores.yaml").write_text(
        "table: stores\ngrain: one row per store_no\nkeys: [store_no]\npii: region\n",
        encoding="utf-8")
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 0
    doc = F.stores()[0].facts()
    columns = {f"{t}.{c}": col for t, e in doc["tables"].items()
               for c, col in e.get("measured", {"columns": {}})["columns"].items()}
    lists = [n for n, c in columns.items() if "values" in c]
    dates = [n for n, c in columns.items() if "min" in c]
    personal = [c["personal"] for c in columns.values() if "personal" in c]
    marked, long_text = personal.count(F.MARKED), personal.count(F.LONG_TEXT)
    assert len(lists) > 5 and marked == 1 and len(personal) > marked + 1
    said = out[out.index("  values "):out.index("  remove it")].splitlines()
    assert said[0] == (
        f"  values       in the file: the list of values of {len(lists)} columns (at "
        f"most 50 different), and the first and last date of {len(dates)} columns")
    assert said[1].strip() == \
        f"lists: {', '.join(lists[:5])} and {len(lists) - 5} more"
    assert said[2].strip().startswith(f"no value of {len(personal)} other columns: ")
    assert "1 marked pii in a contract" in said[2]
    assert said[3].strip() == (
        "to keep none: --no-values for this database, or facts_values: false in "
        f"{settings.user_config_label()} for all")
    assert F.stores()[0].path(F.FACTS) in said[4]
    _code, out, _err = run(capsys, "init", "--from-db", "shop", "--measure", "--json")
    facts = json.loads(out)["facts"]
    assert facts["values"] == {
        "lists": len(lists), "dates": len(dates), "marked": 1, "long_text": long_text,
        "personal": len(personal) - 1 - long_text, "off": "", "list_columns": lists}
    assert facts["file"] == F.stores()[0].path(F.FACTS)
    _code, out, _err = run(capsys, "facts", "status", "--connection", "shop")
    assert f"stored: the list of values of {len(lists)} columns" in out


def numbers_everywhere(tmp_path: Path) -> tuple[Path, list[str]]:
    """Number columns of every sort, each with its own extremes: keys,
    links, a group, one that can't be settled, computed, with fractions,
    with empty cells, dates as numbers. (the file, the extremes)"""
    ids = [70012345 + 1013 * i for i in range(80)]
    db = database(tmp_path / "x.sqlite",
                  "CREATE TABLE made (made_id INTEGER, twice INTEGER AS (made_id * 2))",
                  people=("person_id INTEGER, joined DATE, birth_date DATE, seen TIMESTAMP, "
                          "epoch INTEGER, day_no INTEGER, day TEXT",
                          [(n, f"2021-03-{1 + i % 28:02d}" if i else "1987-06-05",
                            f"1971-02-{1 + i % 28:02d}", f"2022-01-01 10:00:{i % 60:02d}",
                            1600012345 + 86400 * i, 20240131 + 100 * i,
                            f"2019-{1 + i % 12:02d}-{1 + i % 28:02d}")
                           for i, n in enumerate(ids)]),
                  trips=("trip_id INTEGER, person_id INTEGER, fare DECIMAL(9,2), km REAL, "
                         "gap INTEGER, flag INTEGER",
                         [(91230001 + i, ids[i * 3 % 70], 5555.25 + i, 3.0625 + i / 8,
                           None if i % 3 else 6660001 + i, i % 2) for i in range(400)]),
                  homes=("person_id INTEGER, area INTEGER",
                         [(n, 8880003 + i) for i, n in enumerate(ids)]),
                  line=("row_no INTEGER", [(i,) for i in range(40001, 40081)]),
                  part=("row_no INTEGER", [(i,) for i in range(40001, 40071)]))
    con = sqlite3.connect(db)
    con.executemany("INSERT INTO made (made_id) VALUES (?)",
                    [(45450001 + i,) for i in range(90)])
    con.commit()
    out = []
    for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        for _n, col, kind, *_rest in con.execute(f"PRAGMA table_xinfo({table})").fetchall():
            if kind in ("DATE", "TIMESTAMP") and col != "birth_date" or col == "flag":
                continue
            out += map(str, con.execute(f"SELECT MIN({col}), MAX({col}) FROM {table}")
                       .fetchone())
    con.close()
    return db, out


def test_the_extremes_of_numbers_are_in_no_file(tmp_path, monkeypatch, isolated_home):
    """In none the build writes, at no moment, and in no message. The
    first and last date are kept for a date's type only."""
    db, extremes = numbers_everywhere(tmp_path)
    assert len(set(extremes)) > 20
    written, said = [], []
    real_text, real_open = safewrite.replace_text, safewrite.open_text

    def replace_text(base, path, text, **kw):
        text = text if isinstance(text, str) else "".join(text)
        written.append((path, text))
        return real_text(base, path, text, **kw)

    def open_text(base, path, *a, **kw):
        handle = real_open(base, path, *a, **kw)
        write = handle.write
        handle.write = lambda text: written.append((path, text)) or write(text)
        return handle
    monkeypatch.setattr(F.safewrite, "replace_text", replace_text)
    monkeypatch.setattr(F.safewrite, "open_text", open_text)
    result = build(db, say=said.append)
    assert {Path(p).name for p, _text in written if not p.endswith(".tmp")} == {"facts.json", "store.json",
                                                      "progress.jsonl"}
    said += [*M.summary_lines("x", result), json.dumps(M.summary(result)),
             *F.status_lines("x", F.stores()[0])]
    for where, text in [*written, *(("said", line) for line in said)]:
        assert not [v for v in extremes if v in text], (where, text[:300])
    assert files_holding(isolated_home, extremes) == set()
    assert {(t, c) for t, e in result.doc["tables"].items()
            for c, col in e["measured"]["columns"].items() if "min" in col} == {
        ("main.people", "joined"), ("main.people", "seen")}
    assert column(result, "people", "joined")["min"] == "1987-06-05"
    assert "1971-02-" not in Path(result.path).read_text(encoding="utf-8")
    # What needs the numbers' range still has it.
    assert len(links(result)) >= 2 and result.doc["groups"]
    again = build(db)                            # nothing has to be read again
    assert again.reused == len(result.doc["tables"]) and again.doc == result.doc


def test_a_file_with_the_ranges_of_numbers_loses_them_and_isnt_measured_again(
        shop_db, proj, capsys, monkeypatch, isolated_home):
    """As an earlier version left it: facts.json and a build that was stopped."""
    with monkeypatch.context() as earlier:
        earlier.setattr(F, "keeps_range", lambda type_: True)
        run(capsys, "init", "--from-db", "shop", "--measure")
        old = F.stores()[0].facts()
    store = F.stores()[0]
    with monkeypatch.context() as earlier:          # the build without the command
        earlier.setattr(F, "keeps_range", lambda type_: True)
        build(shop_db)
    other = next(s for s in F.stores() if s.folder != store.folder)

    def down():
        raise errors.AdapterError("can't connect")
    said: list[str] = []
    with pytest.raises(errors.AdapterError):
        M.build(target(shop_db), down, say=said.append)
    assert F.strip_ranges(other.facts_as_stored()) == 0 and F.REMOVED_RANGES in said
    numbers = {(t, c): col["max"] for t, e in old["tables"].items()
               for c, col in e.get("measured", {"columns": {}})["columns"].items()
               if type(col.get("max")) in (int, float) and "values" not in col}
    assert len(numbers) > 5
    _code, out, _err = run(capsys, "facts", "status", "--connection", "shop")
    assert "stored by an earlier version. The next --measure removes them first" in out
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 0 and err.count("smallest") == 1 and f"truequery: {F.REMOVED_RANGES}" in err
    assert "only the row counts" in out
    new = json.loads(Path(store.path(F.FACTS)).read_text(encoding="utf-8"))
    for (t, c) in numbers:
        assert not {"min", "max"} & new["tables"][t]["measured"]["columns"][c].keys()
    assert F.strip_ranges(new) == 0 and F.strip_ranges(old) >= len(numbers)
    for key in ("links", "near_copies", "groups", "cant_tell", "tables"):
        assert new[key] == old[key], key
    _code, out, _err = run(capsys, "facts", "status", "--connection", "shop")
    assert "earlier version" not in out


def test_a_stopped_build_says_where_to_see_what_is_stored(proj, capsys, monkeypatch,
                                                          ctrl_c):
    real, calls = M.measure_table, []

    def stop(*a, **kw):
        calls.append(1)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return real(*a, **kw)
    monkeypatch.setattr(M, "measure_table", stop)
    code, _out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 130 and "truequery facts status says what is stored" in err


@pytest.mark.parametrize("seed", range(6))
def test_no_value_where_none_may_be(tmp_path, seed, capsys, monkeypatch, isolated_home):
    R.values_off_and_on(tmp_path, seed, lambda *argv: run(capsys, *argv), monkeypatch)


def test_no_values_takes_them_away_even_if_the_build_cant_start(
        proj, capsys, isolated_home, monkeypatch):
    run(capsys, "init", "--from-db", "shop", "--measure")
    connections = {"shop": {"kind": "sqlite", "path": "data/shop.sqlite"}}
    place = F.resolve(str(proj), "shop", connections)

    def down():
        raise errors.AdapterError("can't connect")
    with pytest.raises(errors.AdapterError):
        M.build(place, down, values=False)
    assert files_holding(isolated_home, S.SECRETS) == set()


def test_a_contract_can_mark_a_column(proj, capsys, isolated_home):
    run(capsys, "init", "--from-db", "shop", "--measure")
    draft = proj / "contracts/orders.yaml"
    contract = yaml.safe_load(draft.read_text(encoding="utf-8"))
    contract["columns"]["status"]["pii"] = True
    draft.write_text(yaml.safe_dump(contract), encoding="utf-8")
    code, _out, _err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 0
    doc = json.loads(Path(F.stores()[0].path(F.FACTS)).read_text(encoding="utf-8"))
    status = doc["tables"]["main.orders"]["measured"]["columns"]["status"]
    assert status["personal"] == "pii: true in a contract" and "values" not in status

    # One whose marks can't be read could have marked anything.
    draft.write_text("version: 2\ncolumns: [pii", encoding="utf-8")
    code, _out, err = run(capsys, "init", "--from-db", "shop", "--measure", "--fresh")
    assert code == 2 and "(contracts/orders.yaml: not valid YAML" in err


def test_another_project_cant_bring_a_marked_column_back(proj, tmp_path, capsys, shop_db):
    """Two projects on one database share its facts; one contract marks
    `status`."""
    private = {"orders": {"status"}}
    build(shop_db, private=private)
    for more in ({}, {"fresh": True}):
        result = build(shop_db, **more)
        assert column(result, "orders", "status")["personal"] == "pii: true in a contract"


CONTRACT = """version: 2
dataset: {dataset}
kind: table
location: {{connection: {connection}, relation: {relation}}}
grain: one row per id
keys: [id]
columns:
  id: {{type: integer}}
  shade: {{type: string, pii: true}}
"""


@pytest.mark.parametrize("connection,relation,hidden", [
    ("shop_ro", "main.people", True),          # another name for the same file
    ("linked", "main.people", True),
    ("shop_ro", "people", True),
    ("undeclared", "other.people", True),      # can't tell: the names decide
    ("shop", "main.a.b", True),                # the table's name has a dot
    ("elsewhere", "main.people", False),       # surely another database
    ("warehouse", "main.people", False),
])
def test_a_mark_counts_whatever_the_connection_is_called(
        tmp_path, monkeypatch, capsys, connection, relation, hidden):
    root = tmp_path / "p"
    (root / "contracts").mkdir(parents=True)
    people = ("id INTEGER, shade TEXT", [(i, f"zz{i % 5}") for i in range(30)])
    database(root / "s.db", people=people, **{'"a.b"': people})
    database(root / "e.db", people=people)
    try:
        (root / "l.db").symlink_to(root / "s.db")
    except OSError:
        pytest.skip("no symbolic links here")
    (root / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: s.db}\n"
        "  shop_ro: {kind: sqlite, path: s.db}\n  linked: {kind: sqlite, path: l.db}\n"
        "  elsewhere: {kind: sqlite, path: e.db}\n"
        "  warehouse: {kind: postgres, dsn_env: NOT_SET}\n```\n", encoding="utf-8")
    (root / "contracts/one.yaml").write_text(CONTRACT.format(
        dataset="one", connection=connection, relation=relation), encoding="utf-8")
    monkeypatch.chdir(root)
    assert run(capsys, "init", "--from-db", "shop", "--measure")[0] == 0
    doc = json.loads(Path(F.stores()[0].path(F.FACTS)).read_text(encoding="utf-8"))
    table = "main.a.b" if relation == "main.a.b" else "main.people"
    shade = doc["tables"][table]["measured"]["columns"]["shade"]
    assert ("values" not in shade and shade["personal"] == F.MARKED) is hidden


@pytest.mark.parametrize("listed, hidden", [
    ("[shade]", True), ("shade", True), ("' Shade '", True), ("[SHADE]", True),
    ("[{column: shade}]", True), ("[]", False), ("", False), ("['']", False),
    ("{shade: true}", True), ("shade, name", True), ("shade name", True),
    ("[[shade]]", True), ("[{name: shade}]", True), ("[people.shade]", True),
    ("true", None), ("7", None), ("[shade, 7]", None), ("all", None)])
def test_a_version_1_contract_lists_its_pii_columns(tmp_path, capsys, monkeypatch,
                                                    isolated_home, listed, hidden):
    """As every other command reads them. A mark that names no column stops
    the build: it could have meant any."""
    root = tmp_path / "p"
    (root / "contracts").mkdir(parents=True)
    database(root / "s.db", people=("id INTEGER, shade TEXT", [
        (i, ("teal", "rust")[i % 2]) for i in range(40)]))
    (root / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: s.db}\n```\n",
        encoding="utf-8")
    (root / "contracts/people.yaml").write_text(
        f"table: people\ngrain: one row per id\nkeys: [id]\npii: {listed}\n",
        encoding="utf-8")
    monkeypatch.chdir(root)
    code, _out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    if hidden is None:
        assert code == 2 and "Nothing was measured" in err
        assert "(contracts/people.yaml: pii must be a list of column names)" in err
        assert files_holding(isolated_home, ["teal"]) == set()
        return
    assert code == 0
    doc = json.loads(Path(F.stores()[0].path(F.FACTS)).read_text(encoding="utf-8"))
    shade = doc["tables"]["main.people"]["measured"]["columns"]["shade"]
    assert (shade.get("personal") == F.MARKED and "values" not in shade) is hidden
    assert (files_holding(isolated_home, ["teal"]) == set()) is hidden


V2 = CONTRACT.replace("  shade: {{type: string, pii: true}}\n", "{more}")


@pytest.mark.parametrize("text, hidden", [
    # The second file for the table: not used, its marks are.
    (CONTRACT, True), ("table: people\ngrain: one row per id\nkeys: [id]\npii: [shade]\n", True),
    # With a mistake and a mark: it could mean any column of any table.
    (CONTRACT + "colour: 3\n", None),
    ("table: people\npii: [shade]\n", None),
    (V2.replace("\ncolumns:", "\ncolums:") + "", False),
    (V2, False),
    ("version: 2\ncolums: {{shade: {{pii: true}}}}\n", None),
    ("version: 2\ndataset: crm\nlocation: {{relaton: people}}\n"
     "columns: {{shade: {{tags: [pii]}}}}\n", None),
    ("version: 2\ndataset: crm\nlocation: {{path: crm.csv}}\n"
     "colums: {{shade: {{pii: true}}}}\n", None),
    ("table: pets\npii: [shade]\n", None),
    ("table: people\ngrain: one row per id\nkeys: [id]\npii: [shade]\npii: []\n", None),
    ("table: pets\ngrain: one row per id\nkeys: [id]\npii: [shade]\n", False),
    ("version: 2\ndataset: people\ncolums: {{shade: {{pii: false}}}}\n", False),
    ("table: people\ncolumns: [pii", None),                        # not YAML
    ("table: people\ncolumns: [", False),                          # no mark in it
])
def test_marks_are_read_as_everywhere_else(tmp_path, capsys, monkeypatch, isolated_home,
                                           text, hidden):
    root = tmp_path / "p"
    (root / "contracts").mkdir(parents=True)
    database(root / "s.db", people=("id INTEGER, shade TEXT", [
        (i, ("teal", "rust")[i % 2]) for i in range(40)]))
    (root / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: s.db}\n```\n",
        encoding="utf-8")
    (root / "contracts/a.yaml").write_text(
        "table: people\ngrain: one row per id\nkeys: [id]\n", encoding="utf-8")
    (root / "contracts/b.yaml").write_text(text.format(
        dataset="people", connection="shop", relation="main.people", more=""),
        encoding="utf-8")
    monkeypatch.chdir(root)
    code, _out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == (2 if hidden is None else 0), err
    if hidden is None:
        assert "contracts/b.yaml" in err
    assert (files_holding(isolated_home, ["teal"]) == set()) is (hidden is not False)


@pytest.mark.parametrize("earlier", [None, "a whole build", "a stopped build"])
def test_the_error_names_the_file_and_its_mistake(proj, capsys, isolated_home, earlier):
    """The values stored before stay where they are, unread. The message says
    so, and how to delete them, only when there are any."""
    if earlier:
        run(capsys, "init", "--from-db", "shop", "--measure")
    else:       # only the choice about values is there, and the lock
        from truequery import project
        F.turn_values_off(F.resolve(
            str(proj), "shop", project.load_config(str(proj))["connections"]))
    if earlier == "a stopped build":
        Path(F.stores()[0].path(F.FACTS)).rename(F.stores()[0].path(F.PROGRESS))
    before = files_holding(isolated_home, S.LISTED)
    assert bool(before) is bool(earlier)
    (proj / "contracts").mkdir(exist_ok=True)
    (proj / "contracts/depots.YAML").write_text(
        "table: depots\npii: [x]\n", encoding="utf-8")
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2 and not out
    assert err.strip().endswith(
        "TrueQuery can't tell which columns to leave out: the pii marks of "
        "contracts/depots.YAML can't be read, or can't be relied on while the file has a "
        "mistake (contracts/depots.YAML: missing keys ['grain', 'keys']). Nothing was "
        "measured" + (
            ". An earlier build's file is still there: no value from it is shown until this "
            "is fixed, and `truequery facts forget --connection shop` deletes it"
            if earlier else ""))
    assert files_holding(isolated_home, S.LISTED) == before
    if earlier:
        assert run(capsys, "facts", "forget", "--connection", "shop")[0] == 0
        assert not files_holding(isolated_home, S.LISTED)


def test_a_contracts_folder_that_cant_be_read_stops_the_build(
        proj, capsys, monkeypatch, isolated_home):
    (proj / "contracts").mkdir(exist_ok=True)
    real = os.listdir

    def listdir(path="."):
        if str(path).rstrip(os.sep).endswith("contracts"):
            raise PermissionError(13, "Permission denied")
        return real(path)
    monkeypatch.setattr(os, "listdir", listdir)
    code, _out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2 and "(contracts/: cannot read directory" in err
    assert files_holding(isolated_home, S.SECRETS) == set()


def test_init_from_db_says_which_folder_cant_be_read(proj, capsys, monkeypatch):
    """Without --measure too: it ended in a traceback."""
    (proj / "contracts").mkdir(exist_ok=True)
    real = os.listdir

    def listdir(path="."):
        if str(path).rstrip(os.sep).endswith("contracts"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)
    monkeypatch.setattr(os, "listdir", listdir)
    code, out, err = run(capsys, "init", "--from-db", "shop")
    assert (code, out) == (2, "")
    assert err == ("truequery: init --from-db: contracts can't be read or written: "
                   "Permission denied\n")


@pytest.mark.parametrize("column, table", [
    ('"shade "', "people"), ('"Sha de"', "people"), ("shade", '"peo""ple"'),
    ("shade", '"a.b"'), ("shade", '"people "')])
def test_a_mark_finds_names_with_quotes_and_spaces(tmp_path, column, table):
    path = database(tmp_path / "s.db", **{table: (f"id INTEGER, {column} TEXT", [
        (i, ("teal", "rust")[i % 2]) for i in range(40)])})
    (tmp_path / "contracts").mkdir()

    def plain(name: str) -> str:
        return name[1:-1].replace('""', '"') if name.startswith('"') else name
    (tmp_path / "contracts/c.yaml").write_text(yaml.safe_dump({
        "table": f"main.{plain(table)}", "grain": "one row per id", "keys": ["id"],
        "pii": [plain(column)]}), encoding="utf-8")
    connections = {"shop": {"kind": "sqlite", "path": "s.db"}}
    private = M.private_columns(str(tmp_path), connections,
                                F.resolve(str(tmp_path), "shop", connections), "shop")
    result = build(path, private=private)
    got = result.doc["tables"][f"main.{plain(table)}"]["measured"]["columns"][plain(column)]
    assert got["personal"] == F.MARKED and "values" not in got


@pytest.mark.parametrize("text", (
    CONTRACT.format(dataset="crm", connection="shop", relation="main.people"),
    CONTRACT.format(dataset="crm", connection="shop", relation="People"),
    CONTRACT.format(dataset="people", connection="other", relation="x"),
    "table: people\ngrain: one row per id\nkeys: [id]\n",
    "table: main.People\ngrain: one row per id\nkeys: [id]\n",
    # Not valid, but they name it.
    "version: 2\ndataset: People\ncolums: {}\n",
    "version: 2\nlocation: {connection: shop, relation: main.people}\n",
    "version: 2\nlocation:\n  connection: shop\n  relation: 'main.people'  # crm\nx: [\n",
    "dataset: people\ncolumns:\n\t- id\n",
    # The first name counts, not one in a note or a rule further down.
    "table: people\nnote: [\n  table: fees\n",
    "dataset: crm\nlocation:\n  relation: \"main.people\"\n"
    "reconciles_with:\n  - against: fees\n    relation: equal\nx: [\n",
    # A file's contract takes the name.
    "version: 2\ndataset: people\nlocation: {path: x/people.csv}\n",
))
def test_no_second_draft_for_a_table_a_contract_describes(
        tmp_path, capsys, monkeypatch, text):
    root = tmp_path / "project"
    (root / "contracts").mkdir(parents=True)
    database(root / "x.sqlite", people=("id INTEGER", [(1,)]), fees=("id INTEGER", [(1,)]))
    (root / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: x.sqlite}\n"
        "  other: {kind: sqlite, path: y.sqlite}\n```\n", encoding="utf-8")
    (root / "contracts/crm_people.yaml").write_text(text, encoding="utf-8")
    monkeypatch.chdir(root)
    code, out, _err = run(capsys, "init", "--from-db", "shop")
    assert code == 0 and sorted(os.listdir(root / "contracts")) == [
        "crm_people.yaml", "fees.yaml"]
    reason = "a contract for a dataset of that name exists" if \
        "connection: other" in text or "path: " in text else "already has a contract"
    assert f"kept: main.people: {reason} (contracts/crm_people.yaml)" in out
    assert "1 draft contract written, 1 kept" in out


def test_a_contract_of_another_table_stops_no_draft(tmp_path, capsys, monkeypatch):
    root = tmp_path / "project"
    (root / "contracts").mkdir(parents=True)
    database(root / "x.sqlite", people=("id INTEGER", [(1,)]))
    (root / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: x.sqlite}\n"
        "  other: {kind: sqlite, path: y.sqlite}\n```\n", encoding="utf-8")
    for name, text in (
            ("a", CONTRACT.format(dataset="a", connection="other", relation="main.people")),
            ("b", "x: [people\n"), ("c", "- people\n"), ("d", "location: people\n"),
            # No such day: YAML's reader raises a plain ValueError.
            ("e", "dataset: e\nreviewed: 2024-02-30\n")):
        (root / f"contracts/{name}.yaml").write_text(text, encoding="utf-8")
    monkeypatch.chdir(root)
    assert run(capsys, "init", "--from-db", "shop")[0] == 0
    assert (root / "contracts/people.yaml").exists()


def test_a_files_contract_takes_only_its_own_name(tmp_path):
    """`orders.csv` clashes with neither draft of two tables `orders`."""
    (tmp_path / "contracts").mkdir()
    (tmp_path / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: x.sqlite}\n```\n",
        encoding="utf-8")
    (tmp_path / "contracts/orders.yaml").write_text(
        "version: 2\ndataset: orders\nlocation: {path: x/orders.csv}\n", encoding="utf-8")
    tables = [TableMeta(relation=f"{s}.orders", columns=(
        ColumnMeta("id", "integer", "integer", False, None),), primary_key=("id",),
        unique_keys=(), approx_rows=None) for s in ("sales", "hr")]
    got = fromdb.plan(str(tmp_path), "shop", tables)
    assert [d["name"] for d in got["drafts"]] == ["sales_orders", "hr_orders"]
    assert got["kept"] == []


def test_mysql_marks_count_by_name_whatever_the_host(tmp_path, monkeypatch):
    """`localhost` and `127.0.0.1`, or two users, can be one database."""
    root = tmp_path
    (root / "contracts").mkdir()
    (root / "DATA.md").write_text("# DATA.md\n", encoding="utf-8")
    monkeypatch.setenv("A", "mysql://ro:x@localhost/shop")
    monkeypatch.setenv("B", "mysql://rw:x@127.0.0.1/shop")
    connections = {"a": {"kind": "mysql", "dsn_env": "A"},
                   "b": {"kind": "mysql", "dsn_env": "B"}}
    (root / "contracts/p.yaml").write_text(CONTRACT.format(
        dataset="p", connection="b", relation="shop.people"), encoding="utf-8")
    marks = M.private_columns(str(root), connections,
                              F.resolve(str(root), "a", connections), "a")
    assert F.marked_columns(marks, "shop.people") == {"shade"}


def test_a_mark_holds_even_when_the_run_stops(proj, capsys, isolated_home):
    run(capsys, "init", "--from-db", "shop", "--measure")
    draft = proj / "contracts/orders.yaml"
    contract = yaml.safe_load(draft.read_text(encoding="utf-8"))
    contract["columns"]["status"]["pii"] = True
    draft.write_text(yaml.safe_dump(contract), encoding="utf-8")
    (proj / "data/shop.sqlite").write_bytes(b"not a database, at all")
    code, _out, _err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2
    doc = json.loads(Path(F.stores()[0].path(F.FACTS)).read_text(encoding="utf-8"))
    status = doc["tables"]["main.orders"]["measured"]["columns"]["status"]
    assert status["personal"] == F.MARKED and "values" not in status


def test_no_values_works_without_the_contracts_or_the_database(
        proj, capsys, isolated_home, monkeypatch):
    base = ["init", "--from-db", "shop", "--measure"]
    run(capsys, *base)
    bad = proj / "contracts/bad.yaml"
    bad.write_text("pii: [", encoding="utf-8")
    code, _out, err = run(capsys, *base, "--no-values")
    assert code == 2 and "removed the values stored before" in err
    assert files_holding(isolated_home, S.LISTED) == set()
    bad.unlink()
    assert run(capsys, *base)[0] == 0                     # and it is remembered
    assert files_holding(isolated_home, S.LISTED) == set()
    run(capsys, *base, "--values")
    assert files_holding(isolated_home, S.LISTED)
    (proj / "data/shop.sqlite").unlink()
    code, _out, err = run(capsys, *base, "--no-values")
    assert code == 2 and "isn't there" in err
    assert files_holding(isolated_home, S.LISTED) == set()
    # When the facts can't be found, it says the values are still there.
    (proj / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: mysql, dsn_env: NOT_SET}\n```\n",
        encoding="utf-8")
    code, _out, err = run(capsys, *base, "--no-values")
    assert code == 2 and "any values in them are still there" in err


@pytest.mark.parametrize("text", ["", "{", '{"version": 2, "values": true}'])
def test_a_damaged_choice_never_brings_values_back(proj, capsys, isolated_home, text):
    base = ["init", "--from-db", "shop", "--measure"]
    run(capsys, *base)
    Path(F.stores()[0].path(F.STORE)).write_text(text, encoding="utf-8")
    code, out, err = run(capsys, *base)
    assert code == 0 and err.count("can't be read") == 1
    assert "none in the file" in out
    assert files_holding(isolated_home, S.LISTED) == set()
    run(capsys, *base)
    assert files_holding(isolated_home, S.LISTED) == set()


def test_a_cache_inside_the_project_is_refused(proj, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(proj / ".cache"))
    before = sorted(proj.rglob("*"))
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2 and out == "" and "XDG_CACHE_HOME" in err
    assert sorted(proj.rglob("*")) == before


def test_one_odd_name_never_stops_the_rest(proj, capsys):
    con = sqlite3.connect(proj / "data/shop.sqlite")
    con.execute('CREATE TABLE fees ("Price (EUR)" REAL, "a\x1b[31mb" INTEGER)')
    con.execute('CREATE TABLE "odd \x1b[31m" (x INTEGER)')
    con.close()
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 0 and "\x1b" not in out + err
    said = "a contract can't hold the column name 'Price (EUR)' (and 1 more)"
    first = err.index(f"main.fees gets no draft contract: {said}")
    assert first < err.index("[1/")                       # before the hours of work
    assert f"kept: main.fees: no draft: {said}" in out
    assert "measured shop: 16 tables" in out
    assert (proj / "contracts/orders.yaml").exists()
    # Every table has a contract now, and rows were read all the same.
    code, out, _err = run(capsys, "init", "--from-db", "shop", "--measure", "--fresh")
    assert code == 0 and "no table was scanned" not in out
    assert "0 draft contracts written" in out and "Read: the catalog and the rows" in out


@pytest.mark.parametrize("error", [ValueError("no draft today"), OSError("full")])
def test_stored_facts_are_always_said(proj, capsys, monkeypatch, error):
    from truequery import fromdb

    def broken(*_a):
        raise error
    monkeypatch.setattr(fromdb, "write", broken)
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2 and str(error) in err
    assert "measured shop: 14 tables" in out and "facts.json" in out
    code, out, _err = run(capsys, "init", "--from-db", "shop", "--measure", "--json")
    assert code == 2 and json.loads(out)["facts"]["tables"] == 14


def test_the_drafts_ask_about_the_measured_key(proj, capsys):
    _code, out, _err = run(capsys, "init", "--from-db", "shop", "--measure")
    orders = (proj / "contracts/orders.yaml").read_text(encoding="utf-8")
    assert "one row per order_id? measured: unique over 1,000 rows" in orders
    items = (proj / "contracts/order_items.yaml").read_text(encoding="utf-8")
    assert "also unique: " in items and "order_id + line" in items
    assert "keys: []" in orders and "no rows" not in orders
    assert "no draft: a contract can't name this table" in out
    visits = (proj / "contracts/visits.yaml").read_text(encoding="utf-8")
    assert "enforces no primary or unique key: what is one row?" in visits
    assert "refunds" in out and "(1 empty)" in out


def test_without_measure_nothing_is_read_or_stored(proj, capsys, monkeypatch):
    monkeypatch.setattr(SQLiteAdapter, "execute_readonly",
                        lambda *a, **k: pytest.fail("a table was read"))
    con = sqlite3.connect(proj / "data/shop.sqlite")
    con.execute("DROP TABLE \"Odd `name\"\" 表\"")
    con.close()
    code, out, _err = run(capsys, "init", "--from-db", "shop")
    assert code == 0 and "Read: the catalog only (no table was scanned)" in out
    assert "no rows\n# were read" in (proj / "contracts/orders.yaml").read_text(
        encoding="utf-8")
    assert F.stores() == []


@pytest.mark.parametrize("spec,words", [
    ("kind: postgres, dsn_env: NOT_SET", "isn't supported on Postgres yet"),
    ("kind: duckdb, path: data/x.duckdb", "isn't supported on DuckDB yet"),
])
def test_other_kinds_are_refused_before_connecting(tmp_path, monkeypatch, capsys,
                                                   spec, words):
    root = S.project(tmp_path / "p", spec)
    monkeypatch.chdir(root)
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2 and words in err and out == ""
    assert os.listdir(root) == ["DATA.md"]


def test_flags_that_need_measure(proj, capsys):
    for argv in (["init", "--measure"], ["init", "--from-db", "shop", "--no-values"],
                 ["init", "--from-db", "shop", "--fresh"],
                 ["init", "--from-db", "shop", "--measure", "--schema", "other"]):
        code, _out, err = run(capsys, *argv)
        assert code == 2 and err, argv
    with pytest.raises(SystemExit):
        cli.main(["init", "--from-db", "shop", "--measure", "--values", "--no-values"])


def stored(home: Path) -> F.Store:
    [path] = home.rglob("store.json")
    return F.Store(path.parent.name)


FOR_SECONDS = ("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r "
               "WHERE n < 300000000) SELECT COUNT(*) FROM r")


def slow(monkeypatch, interrupt, at: int, cls=SQLiteAdapter,
         query: str = FOR_SECONDS) -> None:
    """Query `at` takes seconds, and Ctrl-C comes while it runs."""
    count, real = iter(range(at)), cls.execute_readonly

    def execute_readonly(self, sql, **kw):
        if next(count, None) is None and not done:
            done.append(sql)
            threading.Timer(.3, interrupt).start()
            sql = query
        return real(self, sql, **kw)
    done: list[str] = []
    monkeypatch.setattr(cls, "execute_readonly", execute_readonly)


@pytest.mark.parametrize("at", [18, 45, 90])     # tables, sketches, links
def test_ctrl_c_during_a_query(ctrl_c, proj, capsys, monkeypatch, isolated_home, at):
    run = ["init", str(proj), "--from-db", "shop", "--measure"]
    # Twice: the first writes the drafts, whose marks the next one reads.
    assert cli.main(run) == 0 and cli.main([*run, "--fresh"]) == 0
    whole = timeless(stored(isolated_home).facts())
    with monkeypatch.context() as patch:
        slow(patch, _thread.interrupt_main, at)
        assert cli.main([*run, "--fresh"]) == 130
    assert "stopped. The tables finished so far are kept" in capsys.readouterr().err
    assert stored(isolated_home).pieces()
    assert cli.main(run) == 0
    said = capsys.readouterr().out
    assert "kept from an earlier run" in said
    again = timeless(stored(isolated_home).facts())
    assert again == whole and "query failed" not in json.dumps(again)


def test_ctrl_c_during_another_command(ctrl_c, proj, capsys, monkeypatch):
    (proj / "q.sql").write_text("SELECT id FROM customers\n", encoding="utf-8")
    slow(monkeypatch, _thread.interrupt_main, 0)
    assert cli.main(["verify", "--query", "q.sql", "--connection", "shop"]) == 130
    assert capsys.readouterr().err.endswith("truequery: stopped\n")


def test_a_name_on_the_command_line_is_shown_safely(proj, capsys):
    assert cli.main(["init", str(proj), "--from-db", "shop", "--measure",
                     "--tables", "no\x1b[31mred"]) == 2
    err = capsys.readouterr().err
    assert "not in the database" in err and "\x1b" not in err


def test_a_stop_is_said_plainly(proj, capsys, monkeypatch):
    real, count = SQLiteAdapter.execute_readonly, iter(range(40))

    def stops(self, sql, **kw):
        nonlocal count
        if next(count, None) is None:
            raise KeyboardInterrupt
        return real(self, sql, **kw)
    monkeypatch.setattr(SQLiteAdapter, "execute_readonly", stops)
    code, out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 130 and out == ""
    assert "run the same command to go on" in err
    count = iter(range(40))
    code, _out, err = run(capsys, "init", "--from-db", "shop", "--measure", "--fresh")
    assert code == 130 and "run the same command without --fresh to go on" in err
    code, out, _err = run(capsys, "facts", "status")
    assert "not finished" in out and "of 14 tables done" in out


# -- every number, against another query -------------------------------------------

def random_check(path: Path, seed: int) -> dict:
    """{what: how many numbers were compared}."""
    def q(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'
    con = sqlite3.connect(path)
    made, rng = R.tables(seed, mixed=True), random.Random(seed)
    for name, (cols, rows) in made.items():
        # SQLite checks no declared key, so any two columns can be one.
        other = rng.choice(list(made))
        ends = [", ".join(q(c) for c, _ in rng.sample(made[t][0], 2))
                for t in (name, other)]
        con.execute(f"CREATE TABLE {q(name)} ("
                    + ", ".join(
                        f"{q(c)} {kind.replace('31)', '31) COLLATE NOCASE')}"
                        for c, kind in cols)
                    + f", FOREIGN KEY ({ends[0]}) REFERENCES {q(other)} ({ends[1]}))")
        if rows:
            con.executemany(f"INSERT INTO {q(name)} VALUES "
                            f"({', '.join('?' * len(cols))})", rows)
    con.commit()
    seen: dict[str, int] = {}

    def check(result: M.Result) -> None:
        one = R.Check(result.doc, lambda sql: con.execute(sql).fetchall(), q,
                      lambda x: f"{x} COLLATE BINARY")
        one.everything()
        for what, n in one.seen.items():
            seen[what] = seen.get(what, 0) + n
    try:
        check(build(path))
        changes = R.changes(seed, made, q)
        for sql in changes:
            con.execute(sql)
        con.commit()
        again = build(path)         # only what changed, and all that rests on it
        check(again)
        seen["kept"], seen["changed"] = again.reused, again.changed
        fresh = build(path, fresh=True)
        assert {k: v for k, v in timeless(again.doc).items() if k != "read"} == \
            {k: v for k, v in timeless(fresh.doc).items() if k != "read"}
    finally:
        con.close()
    return seen


def test_every_number_against_plain_sql(tmp_path):
    seen: dict[str, int] = {}
    for seed in range(40):
        try:
            for what, n in random_check(tmp_path / f"{seed}.sqlite", seed).items():
                seen[what] = seen.get(what, 0) + n
        except AssertionError as exc:
            raise AssertionError(f"seed {seed}: {exc}") from None
    # No part of the check is idle.
    assert {w for w, n in seen.items() if n > 5} >= {
        "rows", "nulls", "distinct", "min", "max", "whole", "digits", "max_length",
        "values", "keys", "unique where filled", "columns in common", "kept",
        "changed", "link share", "rows per value",
        "rows per value on the join", "near-copy key", "group",
        "most rows are a value's in one table only", "fewer rows per value over all"}, dict(seen)


def test_a_wrong_connection_name_is_answered_with_the_right_ones():
    both = {"shop": {"kind": "sqlite"}, "crm": {"kind": "sqlite"}}
    with pytest.raises(F.FactsError, match=r"no such connection in DATA.md \(it has: crm, shop\)"):
        F.require_supported(both, "people")
    with pytest.raises(F.FactsError, match="declare it under"):
        F.require_supported({}, "people")
    with pytest.raises(errors.AdapterError, match=r"\(it has: crm, shop\)"):
        adapters.connect(".", "people", both)


def test_a_day_that_doesnt_exist_is_reported_with_its_file(proj, capsys):
    bad = proj / "contracts/sales.yaml"
    bad.parent.mkdir(exist_ok=True)
    bad.write_text("table: sales\npii: [x]\nupdated: 2026-02-31\n", encoding="utf-8")
    code, _out, err = run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 2
    assert "a mistake (contracts/sales.yaml: not valid YAML: day " in err  # 3.14 words the rest its own way
    metric = proj / "metrics/m.yaml"
    metric.parent.mkdir()
    metric.write_text("name: m\nupdated: 2026-02-31\n", encoding="utf-8")
    with pytest.raises(ValueError, match="m.yaml: not valid YAML: day "):
        contract_v2.load_metric(str(metric))


# -- candidates ------------------------------------------------------------------------------

def partly(path: Path, seed: int = 1, hubs: int = 6) -> Path:
    """Tables that each find a part of their values in another one's key:
    under its name, and under a name that says nothing."""
    rng = random.Random(seed)
    ids = rng.sample(range(10 ** 7), 600)
    tables = {}
    for t in range(hubs):
        of = (t + 1) % hubs
        part = rng.choice((0.15, 0.3, 0.4))
        tables[f"h{t}"] = (f"h{t}_id INTEGER PRIMARY KEY, label TEXT",
                           [(i + t, f"n{i} {t}") for i in ids[:300]])
        tables[f"u{t}"] = (f"u{t}_id INTEGER PRIMARY KEY, h{of}_id INTEGER, odd INTEGER", [
            (10 ** 8 + j * 7 + t,
             rng.choice(ids[:300]) + of if rng.random() < part else
             2 * 10 ** 7 + rng.randrange(10 ** 7),
             rng.choice(ids[:300]) + (of + 1) % hubs if rng.random() < 0.85 else
             9 * 10 ** 7 + j) for j in range(400)])
    con = sqlite3.connect(path)
    for name, (cols, rows) in tables.items():
        con.execute(f"CREATE TABLE {name} ({cols})")
        con.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(rows[0]))})", rows)
    con.commit()
    con.close()
    return path


def candidates(result) -> dict:
    return {(c["from"]["table"][5:], c["from"]["columns"][0], c["to"]["table"][5:]): c
            for c in result.doc["link_candidates"]}


def test_pairs_below_the_bar_are_kept_apart_from_links(tmp_path):
    db = partly(tmp_path / "x.sqlite")
    got = build(db)
    assert not got.doc["links"] and not got.doc["near_copies"] and not got.doc["groups"]
    found = candidates(got)
    by_name = {k: c for k, c in found.items() if c["why"] == ["named after the table"]}
    assert by_name.keys() == {(f"u{t}", f"h{(t + 1) % 6}_id", f"h{(t + 1) % 6}")
                              for t in range(6)}
    assert any(c["why"] == ["values"] for c in found.values())
    con = sqlite3.connect(db)
    for (a, x, b), c in found.items():
        y = c["to"]["columns"][0]
        met, mine, most = con.execute(
            f"SELECT count(DISTINCT b.{y}), count(DISTINCT a.{x}), (SELECT max(n) FROM (SELECT "
            f"count(*) n FROM {a} JOIN {b} ON {b}.{y} = {a}.{x} GROUP BY {a}.{x})) "
            f"FROM {a} a LEFT JOIN {b} b ON b.{y} = a.{x}").fetchone()
        assert c["measured"]["share"] == round(met / mine, 4), (a, x, b)
        assert c["rows_per_value"]["from"]["max"] == most
        assert c["measured"]["share"] < (L.VALUES_SHARE if c["why"] == ["values"] else
                                         L.NAMED_SHARE)
    con.close()


@pytest.mark.parametrize("what, unit", [("MAX_QUERIES", "queries"), ("MAX_ROWS", "rows")])
def test_a_limit_among_the_candidates_ends_at_the_same_ones(tmp_path, monkeypatch, what, unit):
    """The links are done then: the next run compares only what is left."""
    db = partly(tmp_path / "x.sqlite", seed=2)
    whole = build(db)
    assert len(whole.doc["link_candidates"]) > 5
    limit = int(whole.doc["read"][unit] * 0.8)
    calls, count = [], {"_candidate": [], "_key_link": []}
    for name, real in [(n, getattr(L, n)) for n in count]:
        def counted(*a, name=name, real=real):
            count[name].append((a[0].name, a[1].name, a[1].table.name))
            return real(*a)
        monkeypatch.setattr(L, name, counted)
    again = M.build

    def noted(*a, **kw):
        for some in count.values():
            some.clear()
        out = again(*a, **kw)
        calls.append({n: list(some) for n, some in count.items()})
        return out
    monkeypatch.setattr(M, "build", noted)
    runs = ends_the_same(db, whole, what, limit, monkeypatch)
    assert len(runs) == 2 == len(calls)
    assert calls[0]["_key_link"] and not calls[1]["_key_link"]
    assert calls[1]["_candidate"]
    # Only those the limit stopped are tried twice: one it left without its
    # rows per value, and the next.
    assert len({*calls[0]["_candidate"][:-2]} & {*calls[1]["_candidate"]}) == 0
    first = runs[0].doc
    assert F.limited(first) and first["link_candidates"]
    assert first["links"] == whole.doc["links"]


def test_a_table_cut_short_twice_keeps_what_was_counted(tmp_path, monkeypatch):
    """Eight texts that only a query tells from a key's: each counted once."""
    def code(i):
        return f"WHSE{i * 7919 % 1000003:07d}-MAINSITE"
    monkeypatch.setattr(L, "CANDIDATE_QUERIES", 0)
    monkeypatch.setattr(L, "CANDIDATE_COST", 0)
    names = [f"bin_{c}" for c in "abcdefgh"]
    db = database(
        tmp_path / "x.sqlite",
        moves=("move_id INTEGER PRIMARY KEY, " + ", ".join(f"{n} TEXT" for n in names), [
            (i * 31 + 10 ** 6, *(code(i % 150 + 400 * at) for at in range(8))) for i in range(600)]),
        **{f"t{at}": (f"{name} TEXT PRIMARY KEY, size INTEGER", [
            (code(i + 400 * at + 5000), i % 7) for i in range(200)])
           for at, name in enumerate(names)})
    whole = build(db)
    assert [s["column"] for s in whole.doc["same_names"]] == names
    runs = ends_the_same(db, whole, "MAX_QUERIES", 56, monkeypatch)
    assert len(runs) > 3
    assert runs[-1].doc["same_names"] == whole.doc["same_names"]


def test_candidates_cost_no_more_than_their_share(tmp_path, monkeypatch):
    db = partly(tmp_path / "x.sqlite", seed=3)
    more = build(db)
    monkeypatch.setattr(L, "CANDIDATE_COST", 0)
    monkeypatch.setattr(L, "CANDIDATE_QUERIES", 0)
    none = build(db, fresh=True)
    assert none.doc["link_candidates"] == [] and none.doc["link_candidates_more"] > 5
    extra = more.doc["read"]["queries"] - none.doc["read"]["queries"]
    assert 0 < extra <= 30
    for name in ("links", "groups", "near_copies", "cant_tell", "not_checked"):
        assert more.doc[name] == none.doc[name]


def test_few_candidates_per_column_and_table(tmp_path, monkeypatch):
    """Twelve columns that each find a fifth of their values in a key."""
    monkeypatch.setattr(L, "CANDIDATE_QUERIES", 1000)
    rng = random.Random(5)
    ids = rng.sample(range(10 ** 7), 1200)
    db = tmp_path / "x.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE f (f_id INTEGER PRIMARY KEY, " + ", ".join(
        f"h{t}_id INTEGER" for t in range(12)) + ")")
    for t in range(12):
        con.execute(f"CREATE TABLE h{t} (h{t}_id INTEGER PRIMARY KEY, label TEXT)")
        con.executemany(f"INSERT INTO h{t} VALUES (?, ?)", [
            (i * 12 + t, f"{i} {t}") for i in ids[:400]])
    con.executemany(f"INSERT INTO f VALUES ({', '.join('?' * 13)})", [
        (10 ** 9 + j, *(ids[200 + (j * 7 + t) % 1000] * 12 + t for t in range(12)))
        for j in range(2400)])
    con.commit()
    con.close()
    doc = build(db).doc
    of_f = [c for c in doc["link_candidates"] if "main.f" in (
        c["from"]["table"], c["to"]["table"])]
    assert len(of_f) == L.PER_TABLE and doc["link_candidates_more"] >= 6


def test_two_that_may_point_at_one_key_are_no_pair_of_their_own(tmp_path):
    rng = random.Random(7)
    ids = rng.sample(range(10 ** 7), 1400)
    db = tmp_path / "x.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE store (store_id INTEGER PRIMARY KEY, label TEXT)")
    con.executemany("INSERT INTO store VALUES (?, ?)", [(i, f"n{i}") for i in ids[:300]])
    for n, name in enumerate(("leases", "thefts", "audits")):
        con.execute(f"CREATE TABLE {name} (no INTEGER PRIMARY KEY, store_id INTEGER)")
        con.executemany(f"INSERT INTO {name} VALUES (?, ?)", [
            (10 ** 8 * (n + 1) + j * 7, ids[j // 3 % 200] if j % 3 == 0 else
             ids[300 + (j * 3 + n * 400) % 1000]) for j in range(700)])
    con.commit()
    con.close()
    found = candidates(build(db))
    assert found.keys() == {(t, "store_id", "store") for t in ("leases", "thefts", "audits")}


def test_amounts_under_one_name_are_no_candidates(tmp_path):
    """`amount` and `amount` find each other's numbers by accident, also
    where a short table happens to have none twice."""
    rng = random.Random(6)
    db = tmp_path / "x.sqlite"
    con = sqlite3.connect(db)
    for n in range(3):
        con.execute(f"CREATE TABLE t{n} (t{n}_id INTEGER PRIMARY KEY, amount INTEGER)")
        con.executemany(f"INSERT INTO t{n} VALUES (?, ?)", [
            (10 ** 8 + i * 13 + n * 10 ** 7, amount) for i, amount in enumerate(
                rng.sample(range(500), 60) if n else rng.choices(range(500), k=400))])
    con.commit()
    con.close()
    doc = build(db).doc
    assert doc["link_candidates"] == [] == doc["links"]


def test_the_share_of_two_columns_of_one_name_is_one_the_database_counted(
        tmp_path, monkeypatch):
    """Kept apart from the links: how many values each has of the other."""
    def name(i):
        return f"N{i * 7919 % 1000003:07d}"
    db = database(
        tmp_path / "x.sqlite",
        a=("a_id INTEGER, label TEXT", [(i * 31, name(i)) for i in range(400)]),
        b=("b_id INTEGER, label TEXT", [(i * 37 + 9 ** 6, name(i + 380)) for i in range(100)]),
        c=("c_id INTEGER, label TEXT", [(i * 41 + 9 ** 7, f"z{i}") for i in range(50)]))
    doc = build(db).doc
    got = {tuple(s["tables"]): s["share"] for s in doc["same_names"] if s["column"] == "label"}
    assert got == {("main.a", "main.b"): [0.05, 0.2], ("main.a", "main.c"): [0, 0],
                   ("main.b", "main.c"): [0, 0]}
    assert not links(build(db))
    # Within what the candidates may cost: two queries, then none.
    for allowed in (2, 0):
        monkeypatch.setattr(L, "CANDIDATE_COST", 0)
        monkeypatch.setattr(L, "CANDIDATE_QUERIES", allowed)
        less = build(db, fresh=True).doc
        assert len(less["same_names"]) == allowed
        assert all(s in doc["same_names"] for s in less["same_names"])
        assert less["read"]["queries"] < doc["read"]["queries"]
    monkeypatch.undo()
    # A name in many tables: only against a key. Dates and amounts: never.
    db = database(tmp_path / "y.sqlite", **{
        t: (f"{t}_id INTEGER, label TEXT, seen_on DATE, amount INTEGER", [
            (i * 31 + n * 10 ** 6, name(i // per + n * 320), f"2024-01-{i % 28 + 1:02d}", i % 90)
            for i in range(400)])
        for n, (t, per) in enumerate((("a", 1), ("b", 2), ("c", 2)))})

    def pairs():
        found = build(db, fresh=True).doc["same_names"]
        assert {s["column"] for s in found} == {"label"}
        return {tuple(s["tables"]) for s in found}
    assert ("main.b", "main.c") in pairs()
    monkeypatch.setattr(L, "SAME_TABLES", 2)
    assert pairs() == {("main.a", "main.b"), ("main.a", "main.c")}


def test_no_two_columns_are_compared_twice_for_a_share_of_none(tmp_path, monkeypatch):
    """What the search for links has asked, the candidates don't ask again,
    and it is kept: these texts differ only in the middle."""
    def code(i):
        return f"WHSE{i * 7919 % 1000003:07d}-MAINSITE"
    db = database(
        tmp_path / "x.sqlite",
        bins=("bin_code TEXT PRIMARY KEY, size INTEGER", [(code(i), i % 7) for i in range(200)]),
        moves=("move_id INTEGER PRIMARY KEY, bin_code TEXT", [
            (i * 31 + 10 ** 6, code(i % 150 + 400)) for i in range(600)]))
    asked, real = [], L._Asker.match

    def match(self, a, a_cols, b, b_cols):
        asked.append(frozenset({(a.name, *a_cols), (b.name, *b_cols)}))
        return real(self, a, a_cols, b, b_cols)
    monkeypatch.setattr(L._Asker, "match", match)
    for most in (30, 0):
        asked.clear()
        monkeypatch.setattr(L, "CANDIDATE_QUERIES", most)
        monkeypatch.setattr(L, "CANDIDATE_COST", 0)
        doc = build(db, fresh=True).doc
        assert doc["links"] == [] == doc["link_candidates"]
        assert asked.count(frozenset({("main.bins", "bin_code"), ("main.moves", "bin_code")})) == 1
        assert doc["same_names"] == [{
            "column": "bin_code", "tables": ["main.bins", "main.moves"], "share": [0, 0]}]
