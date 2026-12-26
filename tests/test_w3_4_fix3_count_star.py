"""W3-4 fix round 3: the count-star pass after the independent review.

B1: a LEFT JOIN "matches at most one row" only when its ON sets every key
column, bare, equal to one value from outside the joined table
(`_columns_set_equal`): not `UPPER(r.code) = c.code`, not `r.code = r.code`.

B2: a key on the joined side settles `sql/count-star-after-left-join` only
in the lookup direction. When the kept side's ON columns are a key of the
kept side, the join goes from a parent to its children (at most one child
today, by chance or by rule), and COUNT(*) still gives 1 for a parent with
none: whatever the key's source.

B3: after the rebase onto W3-3's RIGHT and FULL join reading: the nullable
side of a RIGHT JOIN is its left item, and a RIGHT JOIN whose other side is
built unique never lets the pass hide its open left side.

A generic shop written for these tests: customers, their orders (one each
for the first 60 of 100, so orders.cust_code is unique by chance), regions
whose codes differ only in case, a colours lookup and heroes.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from test_w3_4_measured_keys import run

LINE = "cleared by a declared key, not checked against the data."
COUNT_STAR = "sql/count-star-after-left-join"

UPPER = ("SELECT c.cust_code, COUNT(*) AS n FROM customers c LEFT JOIN regions r "
         "ON UPPER(r.rcode) = c.region_code GROUP BY c.cust_code\n")
SELF = ("SELECT c.cust_code, COUNT(*) AS n FROM customers c LEFT JOIN regions r "
        "ON r.rcode = r.rcode AND c.region_code = 'R01' GROUP BY c.cust_code\n")
PLAIN = ("SELECT c.cust_code, COUNT(*) AS n FROM customers c LEFT JOIN regions r "
         "ON r.rcode = c.region_code GROUP BY c.cust_code\n")
PARENT = ("SELECT c.cust_code, COUNT(*) AS order_count FROM customers c "
          "LEFT JOIN orders o ON o.cust_code = c.cust_code GROUP BY c.cust_code\n")
LOOKUP = ("SELECT COUNT(CASE WHEN c.label = 'Blue' THEN 1 END) * 100.0 / COUNT(*) "
          "AS blue_share FROM heroes h LEFT JOIN colours c ON c.id = h.colour_id\n")
RIGHT_LOOKUP = ("SELECT COUNT(CASE WHEN c.label = 'Blue' THEN 1 END) * 100.0 / COUNT(*) "
                "AS blue_share FROM colours c RIGHT JOIN heroes h ON c.id = h.colour_id\n")
RIGHT_WRONG_SIDE = ("SELECT COUNT(*) AS n FROM heroes h RIGHT JOIN colours c "
                    "ON c.id = h.colour_id\n")
RIGHT_BUILT = ("SELECT COUNT(*) AS n FROM heroes h RIGHT JOIN "
               "(SELECT colour_id FROM heroes GROUP BY colour_id) g ON g.colour_id = h.colour_id "
               "LEFT JOIN colours c ON c.id = h.colour_id\n")
KEYS = {"regions": [["rcode"]], "customers": [["cust_code"]],
        "orders": [["order_no"], ["cust_code"]], "colours": [["id"]], "heroes": [["id"]]}


def shop(root: Path, *, keys: str = "none") -> Path:
    """keys: none, database (PRIMARY KEY / UNIQUE), contract or measured."""
    root.mkdir(parents=True)
    con = sqlite3.connect(root / "shop.sqlite")
    pk, uq = (" PRIMARY KEY", " UNIQUE") if keys == "database" else ("", "")
    con.execute(f"CREATE TABLE regions (rcode TEXT{pk}, name TEXT)")
    con.execute(f"CREATE TABLE customers (cust_code TEXT{pk}, region_code TEXT, name TEXT)")
    con.execute(f"CREATE TABLE orders (order_no TEXT{pk}, cust_code TEXT{uq}, amount REAL)")
    con.execute(f"CREATE TABLE colours (id INTEGER{pk}, label TEXT)")
    con.execute(f"CREATE TABLE heroes (id INTEGER{pk}, colour_id INTEGER, name TEXT)")
    con.executemany("INSERT INTO regions VALUES (?, ?)",
                    [(f"{p}{i:02d}", f"region {i}") for p in ("R", "r") for i in range(1, 16)])
    con.executemany("INSERT INTO customers VALUES (?, ?, ?)",
                    [(f"C{i:03d}", f"R{1 + i % 15:02d}" if i % 10 else "R99", f"c{i}")
                     for i in range(1, 101)])
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)",
                    [(f"O{i:03d}", f"C{i:03d}", 10.0 + i) for i in range(1, 61)])
    con.executemany("INSERT INTO colours VALUES (?, ?)",
                    [(i, ("Blue", "Red", "Green")[i % 3]) for i in range(1, 31)])
    con.executemany("INSERT INTO heroes VALUES (?, ?, ?)",
                    [(i, None if i % 9 == 0 else 1 + i % 35, f"h{i}") for i in range(1, 121)])
    con.commit()
    con.close()
    (root / "DATA.md").write_text(
        "# Data\n\n```tq-config\ndefault_connection: shop\nconnections:\n"
        "  shop: {kind: sqlite, path: shop.sqlite}\n```\n", encoding="utf-8")
    if keys == "contract":
        (root / "contracts").mkdir()
        for table, ks in KEYS.items():
            listed = ", ".join("[" + ", ".join(k) + "]" for k in ks)
            (root / "contracts" / f"{table}.yaml").write_text(
                f"version: 2\ndataset: {table}\ntable: {table}\n"
                f"grain: one row per {ks[0][0]}\nkeys: [{listed}]\n", encoding="utf-8")
    if keys == "measured":
        code, out, err = run(root, "init", "--from-db", "shop", "--measure")
        assert code == 0, out + err
        shutil.rmtree(root / "contracts", ignore_errors=True)
    return root


def verify(root: Path, sql: str, name: str = "q.sql"):
    (root / name).write_text(sql, encoding="utf-8")
    code, out, err = run(root, "verify", "--query", name, "--json")
    assert out.strip().startswith("{"), out + err
    doc = json.loads(out)
    static = [f["rule"] for f in doc["static_findings"]]
    lines = [c for c in doc["result_checks"] if c["rule"] == COUNT_STAR]
    return code, static, lines


def flagged(code, static, lines) -> bool:
    """The count-star finding is reported: as the static finding, or as a
    failing line after the declared key's check."""
    return code == 1 and (COUNT_STAR in static
                          or any(x["status"] == "fail" for x in lines))


SOURCES = ["database", "contract", "measured"]


# -- B1 -----------------------------------------------------------------------------

@pytest.mark.parametrize("keys", SOURCES)
@pytest.mark.parametrize("sql", [UPPER, SELF], ids=["upper", "self-equality"])
def test_an_on_that_does_not_pin_the_key_passes_nothing(tmp_path, isolated_home, keys, sql):
    code, static, lines = verify(shop(tmp_path / "s", keys=keys), sql)
    assert flagged(code, static, lines), (code, static, lines)
    assert not any(x["status"] == "pass" for x in lines)


@pytest.mark.parametrize("keys", SOURCES)
def test_the_plain_on_still_passes(tmp_path, isolated_home, keys):
    code, static, lines = verify(shop(tmp_path / "s", keys=keys), PLAIN)
    assert code == 0 and COUNT_STAR not in static
    assert [x["status"] for x in lines] == ["pass"]


# -- B2 -----------------------------------------------------------------------------

@pytest.mark.parametrize("keys", SOURCES)
def test_parent_to_child_is_flagged_whatever_the_key(tmp_path, isolated_home, keys):
    code, static, lines = verify(shop(tmp_path / "s", keys=keys), PARENT)
    assert flagged(code, static, lines), (code, static, lines)
    assert not any(x["status"] == "pass" for x in lines)
    failing = [x for x in lines if x["status"] == "fail"]
    if failing:   # a declared key: the line says why it can't settle it
        assert "holds a different c.cust_code" in failing[0]["why"]


@pytest.mark.parametrize("keys", SOURCES)
def test_the_lookup_direction_still_passes(tmp_path, isolated_home, keys):
    code, static, lines = verify(shop(tmp_path / "s", keys=keys), LOOKUP)
    assert code == 0 and COUNT_STAR not in static
    assert [x["status"] for x in lines] == ["pass"]


def test_parent_to_child_offline_keeps_trusting_a_declared_key(tmp_path, isolated_home):
    """Offline, unchanged: the declared key quiets the rule and says so."""
    root = shop(tmp_path / "s", keys="contract")
    (root / "q.sql").write_text(PARENT, encoding="utf-8")
    code, out, _ = run(root, "detect", "q.sql")
    assert code == 0 and LINE in out


@pytest.mark.parametrize("keys", SOURCES)
@pytest.mark.parametrize("sql", [UPPER, PARENT], ids=["upper", "parent"])
def test_the_hook_names_it_at_stop(tmp_path, isolated_home, keys, sql):
    from test_w3_4_hook_stop import session_with
    root = shop(tmp_path / "s", keys=keys)
    (root / "q.sql").write_text(sql, encoding="utf-8")
    assert COUNT_STAR in session_with(root, "q.sql")


@pytest.mark.parametrize("keys", SOURCES)
def test_the_hook_stays_quiet_on_the_lookup(tmp_path, isolated_home, keys):
    from test_w3_4_hook_stop import session_with
    root = shop(tmp_path / "s", keys=keys)
    (root / "q.sql").write_text(LOOKUP, encoding="utf-8")
    assert COUNT_STAR not in session_with(root, "q.sql")


# -- B3: RIGHT JOIN --------------------------------------------------------------------

@pytest.mark.parametrize("keys", ["database", "contract"])
def test_right_join_nullable_left_side_on_its_key_passes(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys=keys)
    code, static, lines = verify(root, RIGHT_LOOKUP)
    assert code == 0 and [x["status"] for x in lines] == ["pass"]
    assert "the RIGHT JOIN of colours keeps one row per heroes row" in lines[0]["why"]
    if keys == "contract":
        (root / "q.sql").write_text(RIGHT_LOOKUP, encoding="utf-8")
        _, out, _ = run(root, "detect", "q.sql")
        assert "(key colours (id) from a contract)" in out


@pytest.mark.parametrize("keys", ["database", "contract"])
def test_right_join_kept_side_key_settles_nothing(tmp_path, isolated_home, keys):
    """colours is the kept side of `heroes RIGHT JOIN colours`: its key
    says nothing about how many heroes rows each colour meets."""
    root = shop(tmp_path / "s", keys=keys)
    code, static, lines = verify(root, RIGHT_WRONG_SIDE)
    assert code == 1 and COUNT_STAR in static
    assert not any(x["status"] == "pass" for x in lines)
    (root / "q.sql").write_text(RIGHT_WRONG_SIDE, encoding="utf-8")
    _, out, _ = run(root, "detect", "q.sql")
    assert LINE not in out


def test_right_join_built_unique_beside_a_left_join_on_a_key(tmp_path, isolated_home):
    """The RIGHT JOIN's other side is built unique (GROUP BY), but its
    nullable side, heroes, is open: no pass, the finding stays."""
    code, static, lines = verify(shop(tmp_path / "s", keys="database"), RIGHT_BUILT)
    assert code == 1 and COUNT_STAR in static
    assert not any(x["status"] == "pass" for x in lines)


# -- B2 with keys only from the dbt manifest -----------------------------------------

def test_parent_to_child_with_manifest_keys_only(tmp_path, isolated_home):
    """Every key from the manifest, none from a contract or the database:
    the kept side's key (orders.order_id) is found in the manifest's tier,
    so a parent-to-child COUNT(*) stays a finding (a measured run of the
    pairs set caught this one: an empty contract index was read as none)."""
    import copy

    import duckdb
    from test_dbt_manifest import manifest_doc, planted, write_manifest
    root = planted(tmp_path)
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    # One item per order at most, so order_items.order_id is unique by chance.
    con.execute("DELETE FROM order_items WHERE item_id NOT IN "
                "(SELECT MIN(item_id) FROM order_items GROUP BY order_id)")
    con.close()
    doc = manifest_doc()
    [uid] = [k for k in doc["nodes"] if k.startswith("test.planted.unique_orders_order_id")]
    test = copy.deepcopy(doc["nodes"][uid])
    test["name"] = "unique_order_items_order_id"
    test["test_metadata"]["kwargs"]["model"] = test["test_metadata"]["kwargs"]["model"].replace(
        "orders", "order_items")
    test["attached_node"] = test["attached_node"].replace("orders", "order_items")
    test["depends_on"]["nodes"] = [n.replace("orders", "order_items")
                                   for n in test["depends_on"]["nodes"]]
    test["unique_id"] = "test.planted.unique_order_items_order_id.0000000000"
    doc["nodes"][test["unique_id"]] = test
    write_manifest(root / "target" / "manifest.json", doc)
    code, out, err = run(root, "dbt", "facts")
    assert "order_items: order_id" in out, out + err
    parent = ("SELECT o.order_id, COUNT(*) AS n FROM main.orders o "
              "LEFT JOIN main.order_items i ON i.order_id = o.order_id GROUP BY o.order_id\n")
    code, static, lines = verify(root, parent)
    assert flagged(code, static, lines), (code, static, lines)


# -- the kept side a CTE or a subquery: which way the join goes can't be told ----------

KEPT_CTE = ("WITH c AS (SELECT * FROM customers) SELECT COUNT(*) AS n FROM c "
            "LEFT JOIN orders o ON o.cust_code = c.cust_code\n")
KEPT_SUBQUERY = ("SELECT COUNT(*) AS n FROM (SELECT cust_code FROM customers) c "
                 "LEFT JOIN orders o ON o.cust_code = c.cust_code\n")


@pytest.mark.parametrize("keys", SOURCES)
@pytest.mark.parametrize("sql", [KEPT_CTE, KEPT_SUBQUERY], ids=["cte", "subquery"])
def test_a_kept_side_that_isnt_a_table_settles_nothing(tmp_path, isolated_home, keys, sql):
    root = shop(tmp_path / "s", keys=keys)
    code, static, lines = verify(root, sql)
    assert flagged(code, static, lines), (code, static, lines)
    assert not [x for x in lines if x["status"] == "pass"]
