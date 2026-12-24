"""W3-3: sql/count-star-after-left-join on RIGHT and FULL joins.

In `a RIGHT JOIN b`, b is the preserved side and a the nullable one: a b row
with no match is one row with NULLs for a, and COUNT(*) counts it as 1. The
rule used to read the right-hand table as the nullable side for every outer
join, so a declared key on b (the preserved side) hid the miscount, and the
fix text named the wrong table.

Generic shapes only: customers, orders, payments, regions, accounts, tiers.
"""
import pytest

from truequery import keylookup
from truequery.analyzers.sql import check_text

RULE = "sql/count-star-after-left-join"

KEYS = {
    "customers": "[id]",
    "orders": "[id]",
    "payments": "[order_id]",
    "regions": "[id]",
    "accounts": "[id]",
    "profiles": "[account_id]",
    "tiers": "[id]",
}


def _project(tmp_path, tables):
    cdir = tmp_path / "contracts"
    cdir.mkdir()
    for table in tables:
        (cdir / f"{table}.yaml").write_text(
            f"table: {table}\ngrain: one row per key\nkeys: {KEYS[table]}\n",
            encoding="utf-8")
    keylookup.clear_cache()
    return str(tmp_path / "q.sql")


def _check(tmp_path, sql, tables=()):
    path = _project(tmp_path, tables) if tables else str(tmp_path / "q.sql")
    if not tables:
        keylookup.clear_cache()
    res = check_text(sql, path=path)
    return [f for f in res["findings"] if f["rule"] == RULE]


# -- measurement 1: the planted cases (CRITERIA.md) ---------------------------

RJ = """\
SELECT c.id, COUNT(*) AS n_orders
FROM orders o
RIGHT JOIN customers c ON o.customer_id = c.id
GROUP BY c.id;
"""

RJ_OUTER = RJ.replace("RIGHT JOIN", "RIGHT OUTER JOIN")

LEFT_MIRROR = """\
SELECT c.id, COUNT(*) AS n_orders
FROM customers c
LEFT JOIN orders o ON o.customer_id = c.id
GROUP BY c.id;
"""


def test_right_join_without_a_key_names_the_nullable_side(tmp_path):
    found = _check(tmp_path, RJ)
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


def test_right_join_with_the_preserved_side_key_declared_is_flagged(tmp_path):
    """customers.id is declared unique, but customers is the preserved side:
    a customer with no orders still counts 1."""
    found = _check(tmp_path, RJ, ["customers"])
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


def test_right_outer_join_with_a_key_is_flagged(tmp_path):
    found = _check(tmp_path, RJ_OUTER, ["customers"])
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


@pytest.mark.parametrize("tables", [(), ("customers",)], ids=["no-key", "key"])
def test_left_join_mirror_is_flagged(tmp_path, tables):
    found = _check(tmp_path, LEFT_MIRROR, tables)
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


def test_twin_count_of_a_nullable_column_is_quiet(tmp_path):
    sql = RJ.replace("COUNT(*)", "COUNT(o.id)")
    assert _check(tmp_path, sql, ["customers"]) == []


def test_twin_nullable_side_joined_on_its_own_key_is_quiet(tmp_path):
    """customers (the nullable side) is joined on its declared key, so each
    order matches one customer at most: COUNT(*) counts orders, as meant."""
    sql = """\
SELECT o.status, COUNT(*) AS n_orders
FROM customers c
RIGHT JOIN orders o ON c.id = o.customer_id
GROUP BY o.status;
"""
    assert _check(tmp_path, sql, ["customers"]) == []


def test_twin_inner_join_is_quiet(tmp_path):
    sql = RJ.replace("RIGHT JOIN", "JOIN")
    assert _check(tmp_path, sql, ["customers"]) == []


# -- chains mixing LEFT and RIGHT ---------------------------------------------

def test_right_join_after_a_left_join_lookup_is_flagged(tmp_path):
    """The RIGHT JOIN keeps every customer; (orders LEFT JOIN payments) is
    its nullable side. The payments lookup doesn't change that."""
    sql = """\
SELECT c.id, COUNT(*) AS n
FROM orders o
LEFT JOIN payments p ON p.order_id = o.id
RIGHT JOIN customers c ON o.customer_id = c.id
GROUP BY c.id;
"""
    found = _check(tmp_path, sql, ["customers", "payments"])
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


def test_right_join_after_an_inner_join_is_flagged(tmp_path):
    """Two tables on the nullable side: one table's key can't show that
    each region matches one row at most."""
    sql = """\
SELECT r.id, COUNT(*) AS n
FROM orders o
JOIN customers c ON c.id = o.customer_id
RIGHT JOIN regions r ON c.region_id = r.id
GROUP BY r.id;
"""
    found = _check(tmp_path, sql, ["customers", "regions"])
    assert len(found) == 1
    assert "COUNT(c.<key>)" in found[0]["fix"]


def test_right_lookup_then_left_lookup_is_quiet(tmp_path):
    sql = """\
SELECT o.status, COUNT(*) AS n
FROM customers c
RIGHT JOIN orders o ON c.id = o.customer_id
LEFT JOIN payments p ON p.order_id = o.id
GROUP BY o.status;
"""
    assert _check(tmp_path, sql, ["customers", "payments"]) == []


def test_right_lookup_then_left_join_without_a_key_is_flagged(tmp_path):
    sql = """\
SELECT o.status, COUNT(*) AS n
FROM customers c
RIGHT JOIN orders o ON c.id = o.customer_id
LEFT JOIN refunds f ON f.order_id = o.id
GROUP BY o.status;
"""
    found = _check(tmp_path, sql, ["customers"])
    assert len(found) == 1
    assert "COUNT(f.<key>)" in found[0]["fix"]


# -- FULL JOIN: both sides are kept, so both must match once ------------------

def test_full_join_with_one_side_key_is_flagged(tmp_path):
    """Each order matches one customer at most, but a customer with no
    orders is still one row: grouped by customer, it counts 1."""
    sql = """\
SELECT c.id, COUNT(*) AS n
FROM orders o
FULL JOIN customers c ON o.customer_id = c.id
GROUP BY c.id;
"""
    found = _check(tmp_path, sql, ["customers"])
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


def test_full_join_matching_once_both_ways_is_quiet(tmp_path):
    sql = """\
SELECT COUNT(*) AS n
FROM accounts a
FULL OUTER JOIN profiles p ON p.account_id = a.id;
"""
    assert _check(tmp_path, sql, ["accounts", "profiles"]) == []


def test_full_join_with_only_the_left_key_is_flagged(tmp_path):
    """Each order matches one customer at most, but every customer is kept
    too: a customer with no orders counts 1. Count an orders column."""
    sql = """\
SELECT o.id, COUNT(*) AS n
FROM customers c
FULL JOIN orders o ON o.customer_id = c.id
GROUP BY o.id;
"""
    found = _check(tmp_path, sql, ["customers"])
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


# -- Amendment 1: COUNT(*) over a JOIN b LEFT JOIN c, c a lookup by its key ---

LOOKUP_CHAIN = """\
SELECT 100.0 * COUNT(CASE WHEN s.tier = 'gold' THEN 1 END) / COUNT(*) AS share
FROM accounts a
JOIN branches b ON b.id = a.branch_id
LEFT JOIN tiers s ON s.id = a.tier_id;
"""


def test_lookup_chain_with_a_declared_key_is_quiet(tmp_path):
    assert _check(tmp_path, LOOKUP_CHAIN, ["tiers"]) == []


def test_lookup_chain_without_a_declared_key_stays_flagged(tmp_path):
    """Nothing in the SQL says tiers.id is unique, so the checker can't
    tell a lookup from a child table. Declaring the key is the fix."""
    found = _check(tmp_path, LOOKUP_CHAIN)
    assert len(found) == 1


# -- other spellings ----------------------------------------------------------

def test_count_one_after_right_join_is_flagged(tmp_path):
    found = _check(tmp_path, RJ.replace("COUNT(*)", "COUNT(1)"), ["customers"])
    assert len(found) == 1


def test_parenthesized_left_side_is_several_tables(tmp_path):
    sql = """\
SELECT c.id, COUNT(*) AS n
FROM (orders o LEFT JOIN payments p ON p.order_id = o.id)
RIGHT JOIN customers c ON o.customer_id = c.id
GROUP BY c.id;
"""
    found = _check(tmp_path, sql, ["customers", "payments"])
    assert len(found) == 1
    assert "COUNT(o.<key>)" in found[0]["fix"]


def test_right_join_using_the_nullable_side_key_is_quiet(tmp_path):
    sql = """\
SELECT o.status, COUNT(*) AS n
FROM customers c
RIGHT JOIN orders o USING (id)
GROUP BY o.status;
"""
    assert _check(tmp_path, sql, ["customers"]) == []


def test_fix_names_the_outer_join_that_is_not_a_lookup(tmp_path):
    """Two LEFT JOINs, the first a lookup on its declared key: the fix names
    the second, the one whose rows can be missing (it used to name the
    lookup). The finding itself is the same as before."""
    sql = """\
SELECT o.id, COUNT(*) AS n
FROM orders o
LEFT JOIN customers c ON c.id = o.customer_id
LEFT JOIN refunds f ON f.order_id = o.id
GROUP BY o.id;
"""
    found = _check(tmp_path, sql, ["customers"])
    assert len(found) == 1
    assert "COUNT(f.<key>)" in found[0]["fix"]


# -- review round 1: a side the SQL builds to match once ----------------------

PER_CUSTOMER = "(SELECT customer_id, SUM(amount) AS spent FROM orders GROUP BY customer_id)"

LEFT_BUILT_ONCE = f"""\
SELECT c.region, COUNT(*) AS n_customers, SUM(t.spent) AS spent
FROM {PER_CUSTOMER} t
RIGHT JOIN customers c ON t.customer_id = c.id
GROUP BY c.region;
"""


@pytest.mark.parametrize("tables", [(), ("customers",)], ids=["no-key", "key"])
def test_right_join_left_side_built_to_match_once_is_quiet(tmp_path, tables):
    """t has one row per customer, so each customer is one row and
    COUNT(*) counts customers, as in the LEFT JOIN mirror."""
    assert _check(tmp_path, LEFT_BUILT_ONCE, tables) == []


def test_left_join_mirror_of_built_once_is_quiet(tmp_path):
    sql = f"""\
SELECT c.region, COUNT(*) AS n_customers, SUM(t.spent) AS spent
FROM customers c
LEFT JOIN {PER_CUSTOMER} t ON t.customer_id = c.id
GROUP BY c.region;
"""
    assert _check(tmp_path, sql, ["customers"]) == []


def test_right_join_left_cte_built_to_match_once_is_quiet(tmp_path):
    sql = f"""\
WITH t AS {PER_CUSTOMER}
SELECT c.region, COUNT(*) AS n_customers, SUM(t.spent) AS spent
FROM t
RIGHT JOIN customers c ON t.customer_id = c.id
GROUP BY c.region;
"""
    assert _check(tmp_path, sql, ["customers"]) == []


def test_right_join_left_derived_not_unique_is_flagged(tmp_path):
    sql = """\
SELECT c.region, COUNT(*) AS n, SUM(t.amount) AS spent
FROM (SELECT customer_id, amount FROM orders) t
RIGHT JOIN customers c ON t.customer_id = c.id
GROUP BY c.region;
"""
    found = _check(tmp_path, sql, ["customers"])
    assert len(found) == 1
    assert "COUNT(t.<key>)" in found[0]["fix"]


def test_right_join_left_built_once_but_unread_is_flagged(tmp_path):
    """Nothing outside the ON reads t, so the join was meant to add rows:
    the same rule as for a LEFT JOIN."""
    sql = f"""\
SELECT c.region, COUNT(*) AS n
FROM {PER_CUSTOMER} t
RIGHT JOIN customers c ON t.customer_id = c.id
GROUP BY c.region;
"""
    assert len(_check(tmp_path, sql, ["customers"])) == 1


def test_full_join_of_two_grouped_sides_on_their_key_is_quiet(tmp_path):
    """Each side has one row per key: every key is one row. (Flagged
    before this change too.)"""
    sql = """\
SELECT COUNT(*) AS n, SUM(x.total) AS a, SUM(y.total) AS b
FROM (SELECT k, SUM(v) AS total FROM ledger_a GROUP BY k) x
FULL JOIN (SELECT k, SUM(v) AS total FROM ledger_b GROUP BY k) y ON x.k = y.k;
"""
    assert _check(tmp_path, sql) == []


def test_full_join_with_one_side_grouped_is_flagged(tmp_path):
    sql = """\
SELECT COUNT(*) AS n, SUM(x.total) AS a, SUM(y.v) AS b
FROM (SELECT k, SUM(v) AS total FROM ledger_a GROUP BY k) x
FULL JOIN ledger_b y ON x.k = y.k;
"""
    found = _check(tmp_path, sql)
    assert len(found) == 1
    assert "COUNT(y.<key>)" in found[0]["fix"]  # y may repeat; x is proven
