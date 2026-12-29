"""W2-7 fix round 1: a table with several declared one-column keys. Which
key the fan-out check uses must not depend on how the keys are named: of a
table's keys, it takes the one the query's COUNTs (or its GROUP BY) are
about, and names it. The source order (contract, database, dbt) stays."""

from __future__ import annotations

import copy
import json

import pytest
from sqlglot import exp

from truequery import dbtmanifest as DM, keylookup
from truequery import resultcheck as RC

from test_dbt_manifest import fanout, manifest_doc, planted, run, write_manifest


@pytest.fixture(autouse=True)
def _fresh():
    keylookup.clear_cache()
    DM._CACHE.clear()
    yield
    keylookup.clear_cache()
    DM._CACHE.clear()


def two_keys(tmp_path):
    """The planted project, with a second unique column on orders (`code`,
    which sorts before `order_id`) and a dbt `unique` test on it."""
    import duckdb
    root = planted(tmp_path)
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    con.execute("ALTER TABLE orders ADD COLUMN code VARCHAR")
    con.execute("UPDATE orders SET code = 'c' || CAST(order_id AS VARCHAR)")
    con.close()
    doc = manifest_doc()
    [uid] = [k for k in doc["nodes"] if k.startswith("test.planted.unique_orders_order_id")]
    test = copy.deepcopy(doc["nodes"][uid])
    test["name"] = "unique_orders_code"
    test["column_name"] = "code"
    test["test_metadata"]["kwargs"]["column_name"] = "code"
    test["unique_id"] = "test.planted.unique_orders_code.0000000000"
    doc["nodes"][test["unique_id"]] = test
    write_manifest(root / "target" / "manifest.json", doc)
    return root


def orders_check(root, sql):
    (root / "models" / "q.sql").write_text(sql, encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "models/q.sql", "--json")
    [orders] = [c for c in fanout(json.loads(out))
                if c["metrics"].get("table") == "main.orders"]
    return code, orders


def test_both_unique_tests_are_keys(tmp_path):
    root = two_keys(tmp_path)
    found, _, _ = keylookup.manifest_for(str(root / "models"), str(root), None,
                                         stale_check=False)
    keys = {r.name: k for r, k in found.relation_keys().items()}
    assert keys["orders"] == [["code"], ["order_id"]]


def test_a_count_of_one_picked_entity_takes_the_key_it_counts(tmp_path):
    """`code` sorts first, but the query counts order_id: the WHERE picks
    one order, and COUNT(o.order_id) counts its joined rows."""
    root = two_keys(tmp_path)
    code, orders = orders_check(root, (
        "select count(o.order_id) as n from main.orders as o\n"
        "join main.order_items as i on i.order_id = o.order_id\n"
        "where o.order_id = 1\n"))
    assert orders["status"] == "pass", orders
    assert orders["metrics"]["key"] == ["order_id"]
    assert orders["metrics"]["key_source"] == "dbt"
    assert "(order_id)" in orders["why"]
    assert code == 0


def test_a_real_fan_out_is_still_found_with_the_other_key(tmp_path):
    """No COUNT or GROUP BY names either key: the first is used, and the
    double count is found with it."""
    root = two_keys(tmp_path)
    code, orders = orders_check(root, (
        "select o.customer_id, sum(o.amount) as revenue\nfrom main.orders as o\n"
        "join main.order_items as i on i.order_id = o.order_id\n"
        "group by o.customer_id\n"))
    assert orders["status"] == "fail"
    assert orders["metrics"]["key"] == ["code"]
    assert "(code)" in orders["why"]
    assert code == 1


def test_a_count_of_the_other_key_is_still_a_finding(tmp_path):
    """COUNT(o.code) over the joined rows, with no row picked: counting
    orders once each is wrong there, whichever key is used."""
    root = two_keys(tmp_path)
    code, orders = orders_check(root, (
        "select o.customer_id, count(o.code) as orders\nfrom main.orders as o\n"
        "join main.order_items as i on i.order_id = o.order_id\n"
        "group by o.customer_id\n"))
    assert orders["status"] == "fail"
    assert orders["metrics"]["key"] == ["code"]
    assert code == 1


def test_pick_key_ranks_and_keeps_the_sources_order_on_ties():
    keys = [["email"], ["owner_id"]]
    assert RC.pick_key(keys) == ("email",)
    assert RC.pick_key(keys, lambda k: 0 if k == ("owner_id",) else 2) == ("owner_id",)
    assert RC.pick_key(keys, lambda k: 2) == ("email",)
    assert RC.pick_key([["id"]], lambda k: 9) == ("id",)


def test_the_preference_reads_counts_then_the_group_by():
    shape = RC.parse_shape(
        "SELECT o.owner_id, COUNT(p.pet_id) FROM owners o JOIN pets p "
        "ON p.owner_id = o.owner_id GROUP BY o.owner_id", "sqlite")
    counts = [a for a in shape.select.find_all(exp.Count)]
    rank = RC.key_preference(shape, "o", counts)
    assert rank(("owner_id",)) == 1 and rank(("email",)) == 2
    rank = RC.key_preference(shape, "p", counts)
    assert rank(("pet_id",)) == 0
