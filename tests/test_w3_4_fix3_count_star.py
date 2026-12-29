"""W3-4 fix round 3's count-star shapes, after the split (round 5).

Since the owner's split (2026-12-28), `verify --query` and the hook give
`sql/count-star-after-left-join` exactly as the static rule does (W2-7's
behaviour): these shapes, which fix round 3 decided with a key, now check
that no key from the database or the facts file changes it, that a
declared key keeps it quiet as offline (with the offline line), and that
no count-star line is written. The round-3 notes below say what each
shape was written to catch:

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


def static_rule(root: Path, sql: str, name: str = "q.sql") -> bool:
    """`detect`'s count-star result for `sql`: the oracle (W2-7)."""
    (root / name).write_text(sql, encoding="utf-8")
    code, out, err = run(root, "detect", name, "--json")
    return any(f["rule"] == COUNT_STAR for f in json.loads(out)["findings"])


def as_offline(root: Path, sql: str):
    """verify's count-star result equals the static rule's, with no
    count-star line; returns whether it is flagged."""
    offline = static_rule(root, sql)
    code, static, lines = verify(root, sql)
    assert (COUNT_STAR in static) == offline, (offline, static)
    assert not lines, lines
    if offline:
        assert code == 1
    return offline


SOURCES = ["none", "database", "contract", "measured"]
SHAPES = {"upper": UPPER, "self": SELF, "plain": PLAIN, "parent": PARENT,
          "lookup": LOOKUP, "right-lookup": RIGHT_LOOKUP,
          "right-wrong-side": RIGHT_WRONG_SIDE, "right-built": RIGHT_BUILT}
KEPT_CTE = ("WITH c AS (SELECT * FROM customers) SELECT COUNT(*) AS n FROM c "
            "LEFT JOIN orders o ON o.cust_code = c.cust_code\n")
KEPT_SUBQUERY = ("SELECT COUNT(*) AS n FROM (SELECT cust_code FROM customers) c "
                 "LEFT JOIN orders o ON o.cust_code = c.cust_code\n")
SHAPES.update({"kept-cte": KEPT_CTE, "kept-subquery": KEPT_SUBQUERY})


@pytest.mark.parametrize("keys", SOURCES)
def test_every_shape_is_the_static_rule_in_verify(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys=keys)
    got = {name: as_offline(root, sql) for name, sql in SHAPES.items()}
    if keys in ("none", "database", "measured"):
        # No offline key: every shape is flagged, the lookups included.
        assert all(got.values()), got
    else:
        # A contract key on the joined side's ON columns keeps it quiet, as
        # offline (B1's UPPER and B2's parent included: W3-4b's cases).
        assert not got["plain"] and not got["lookup"] and not got["parent"], got
        assert got["right-wrong-side"] and got["right-built"], got


@pytest.mark.parametrize("sql", [PLAIN, PARENT, LOOKUP], ids=["plain", "parent", "lookup"])
def test_verify_says_a_declared_key_kept_it_quiet(tmp_path, isolated_home, sql):
    root = shop(tmp_path / "s", keys="contract")
    (root / "q.sql").write_text(sql, encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql")
    assert code == 0 and LINE in out, out + err


def test_parent_to_child_offline_keeps_trusting_a_declared_key(tmp_path, isolated_home):
    """Offline, unchanged: the declared key quiets the rule and says so."""
    root = shop(tmp_path / "s", keys="contract")
    (root / "q.sql").write_text(PARENT, encoding="utf-8")
    code, out, _ = run(root, "detect", "q.sql")
    assert code == 0 and LINE in out


@pytest.mark.parametrize("keys", SOURCES)
@pytest.mark.parametrize("sql", [UPPER, PARENT, LOOKUP], ids=["upper", "parent", "lookup"])
def test_the_hook_at_stop_is_the_static_rule(tmp_path, isolated_home, keys, sql):
    from test_w3_4_hook_stop import session_with
    root = shop(tmp_path / "s", keys=keys)
    offline = static_rule(root, sql, "w.sql")
    # The finding, in brackets; a declared clear is a warning line (round 6).
    assert (f"[{COUNT_STAR}]" in session_with(root, "w.sql")) == offline


@pytest.mark.parametrize("keys", ["database", "contract"])
def test_right_join_reads_its_left_side_offline(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys=keys)
    (root / "q.sql").write_text(RIGHT_LOOKUP, encoding="utf-8")
    _, out, _ = run(root, "detect", "q.sql")
    if keys == "contract":
        assert "(key colours (id) from a contract)" in out
    (root / "q.sql").write_text(RIGHT_WRONG_SIDE, encoding="utf-8")
    _, out, _ = run(root, "detect", "q.sql")
    assert LINE not in out


def test_manifest_keys_only_are_the_static_rule(tmp_path, isolated_home):
    """Every key from the manifest, none from a contract or the database:
    verify gives what the static rule gives (it reads the manifest)."""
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
    for sql in ("SELECT o.order_id, COUNT(*) AS n FROM main.orders o "
                "LEFT JOIN main.order_items i ON i.order_id = o.order_id GROUP BY o.order_id\n",
                "SELECT i.item_id, COUNT(*) AS n FROM main.order_items i "
                "LEFT JOIN main.orders o ON o.order_id = i.order_id GROUP BY i.item_id\n"):
        as_offline(root, sql)
