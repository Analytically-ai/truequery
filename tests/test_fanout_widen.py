"""`result/join-fanout` on window functions, and (below) on aggregates in
CTEs, derived tables and set-operation branches. Live on SQLite and
DuckDB with the fixture shop, plus a small fleet of machines whose
instances repeat once per setting; the counting queries are also built
and gated for Postgres and MySQL."""

from __future__ import annotations

import sqlite3

import pytest

from resultcheck_shop import by_rule, make_shop, run_cli, verify_json

pytest.importorskip("duckdb")

# machines -> inst (each machine runs one instance) -> settings (several
# per instance). Instance a has 3 settings, b has 1.
FLEET = [
    "CREATE TABLE inst (uuid TEXT PRIMARY KEY, mem INTEGER NOT NULL)",
    "CREATE TABLE machines (id INTEGER PRIMARY KEY, status TEXT NOT NULL, "
    "inst_uuid TEXT NOT NULL)",
    "CREATE TABLE settings (inst_uuid TEXT NOT NULL, k TEXT NOT NULL, "
    "v TEXT, PRIMARY KEY (inst_uuid, k))",
    "INSERT INTO inst VALUES ('a', 100), ('b', 300)",
    "INSERT INTO machines VALUES (1, 'up', 'a'), (2, 'up', 'b'), "
    "(3, 'down', 'a')",
    "INSERT INTO settings VALUES ('a', 'k1', 'x'), ('a', 'k2', 'y'), "
    "('a', 'k3', 'z'), ('b', 'k1', 'x')",
]

# The shape the old check skipped: a windowed average over a join that
# repeats each instance once per setting.
WINDOW_SQL = ("SELECT m.status, AVG(i.mem) OVER (PARTITION BY m.status) AS "
              "avg_mem, m.id, s.k, s.v FROM machines m "
              "JOIN inst i ON i.uuid = m.inst_uuid "
              "JOIN settings s ON s.inst_uuid = i.uuid")


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = make_shop(tmp_path_factory.mktemp("fanwiden"))
    con = sqlite3.connect(root / "data" / "shop.sqlite")
    for stmt in FLEET:
        con.execute(stmt)
    con.commit()
    con.close()
    import duckdb
    dcon = duckdb.connect(str(root / "data" / "shop.duckdb"))
    for stmt in FLEET:
        dcon.execute(stmt)
    dcon.close()
    return root


@pytest.fixture(params=["duck", "lite"])
def conn(request):
    return request.param


def q(sql, monkeypatch, shop, conn, *extra):
    return verify_json(["--sql", sql, "--connection", conn, *extra],
                       monkeypatch, shop)


def fanout(sql, monkeypatch, shop, conn):
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    return by_rule(doc, "result/join-fanout")


# -- 1. window functions ------------------------------------------------------------
def test_window_average_over_a_repeating_join_fires(monkeypatch, shop, conn):
    (f,) = fanout(WINDOW_SQL, monkeypatch, shop, conn)
    assert f["status"] == "fail", f
    # 7 joined rows; (status, instance) pairs: (up, a), (up, b), (down, a)
    assert f["metrics"]["table"] == "inst"
    assert f["metrics"]["joined_rows"] == 7
    assert f["metrics"]["distinct_keys"] == 3
    assert f["metrics"]["window"] == "PARTITION BY m.status"
    assert f["why"] == (
        "inst rows repeat after the join: 7 joined rows for 3 distinct inst "
        "(uuid) per partition, so they are counted 2.33 times each on "
        "average; AVG over inst (a window, PARTITION BY m.status) is "
        "weighted toward the repeated rows")
    assert "pre-aggregate" in f["fix"]


def test_window_over_the_whole_result(monkeypatch, shop, conn):
    sql = ("SELECT o.id, i.sku, SUM(o.amount) OVER () AS total FROM orders o "
           "JOIN order_items i ON i.order_id = o.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"
    assert f["metrics"]["window"] == "OVER ()"
    assert f["metrics"]["joined_rows"] == 9 and f["metrics"]["distinct_keys"] == 6
    assert "per partition" not in f["why"]
    assert "SUM over orders (a window, OVER ()) counts some orders" in f["why"]


def test_window_partition_on_two_columns(monkeypatch, shop, conn):
    sql = ("SELECT o.user_id, o.status, SUM(o.amount) OVER (PARTITION BY "
           "o.user_id, o.status) AS s FROM orders o "
           "JOIN order_items i ON i.order_id = o.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"
    assert f["metrics"]["window"] == "PARTITION BY o.user_id, o.status"


def test_window_on_the_side_that_does_not_repeat_passes(monkeypatch, shop,
                                                       conn):
    # each item row meets one order: items don't repeat
    sql = ("SELECT o.user_id, SUM(i.qty) OVER (PARTITION BY o.user_id) AS q "
           "FROM orders o JOIN order_items i ON i.order_id = o.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass", f
    assert f["why"] == "no fan-out on order_items (PARTITION BY o.user_id window)"


def test_named_window(monkeypatch, shop, conn):
    sql = ("SELECT o.id, AVG(o.amount) OVER w AS a FROM orders o "
           "JOIN order_items i ON i.order_id = o.id "
           "WINDOW w AS (PARTITION BY o.user_id)")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and f["metrics"]["window"] == \
        "PARTITION BY o.user_id"


def test_named_window_with_order_is_running(monkeypatch, shop, conn):
    sql = ("SELECT o.id, SUM(o.amount) OVER w AS a FROM orders o "
           "JOIN order_items i ON i.order_id = o.id "
           "WINDOW w AS (PARTITION BY o.user_id ORDER BY o.id)")
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [f["status"] for f in fs] == ["not_applicable"]
    assert "a running or framed window aggregate" in fs[0]["why"]


@pytest.mark.parametrize("over", [
    "(PARTITION BY o.user_id ORDER BY o.id)",
    "(ORDER BY o.id)",
    "(PARTITION BY o.user_id ROWS BETWEEN UNBOUNDED PRECEDING AND "
    "UNBOUNDED FOLLOWING)",
    "(ORDER BY o.id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)",
])
def test_running_or_framed_window_is_not_measured(monkeypatch, shop, conn,
                                                  over):
    sql = (f"SELECT o.id, SUM(o.amount) OVER {over} AS run FROM orders o "
           "JOIN order_items i ON i.order_id = o.id")
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [f["status"] for f in fs] == ["not_applicable"], fs
    assert "a running or framed window aggregate" in fs[0]["why"]
    assert "window functions" not in fs[0]["why"]


def test_ranking_functions_no_longer_block(monkeypatch, shop, conn):
    # ROW_NUMBER beside a GROUP BY aggregate: the aggregate is measured
    sql = ("SELECT o.user_id, SUM(o.amount) AS s, ROW_NUMBER() OVER "
           "(ORDER BY o.user_id) AS rn FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail", f
    assert "per group" in f["why"]
    # ranking and navigation functions alone: nothing is added up
    for fn in ("ROW_NUMBER()", "RANK()", "DENSE_RANK()", "NTILE(2)",
               "LAG(o.amount)", "LEAD(o.amount)", "FIRST_VALUE(o.amount)"):
        sql = (f"SELECT o.id, {fn} OVER (PARTITION BY o.user_id ORDER BY "
               "o.id) AS r FROM orders o JOIN order_items i "
               "ON i.order_id = o.id")
        (f,) = fanout(sql, monkeypatch, shop, conn)
        assert f["status"] == "not_applicable", (fn, f)
        assert "no aggregate in the SELECT list" in f["why"], (fn, f)


def test_window_over_grouped_rows_is_not_measured(monkeypatch, shop, conn):
    # a share of the total: SUM(SUM(x)) OVER () adds up group rows
    sql = ("SELECT o.user_id, SUM(o.amount) AS s, SUM(o.amount) * 1.0 / "
           "SUM(SUM(o.amount)) OVER () AS share FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id")
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [f["status"] for f in fs] == ["fail", "not_applicable"], fs
    assert fs[0]["metrics"]["table"] == "orders"
    assert "window" not in fs[0]["metrics"]
    assert fs[1]["why"] == ("a window aggregate over grouped rows adds up "
                            "group rows, not table rows, so it isn't measured")


def test_window_quiet_when_nothing_repeats(monkeypatch, shop, conn):
    # one item row per order after the filter: nothing repeats
    sql = ("SELECT o.id, AVG(o.amount) OVER (PARTITION BY o.user_id) AS a "
           "FROM orders o JOIN order_items i ON i.order_id = o.id "
           "WHERE i.sku = 'A'")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass", f


def test_min_max_and_count_star_windows_measure_nothing(monkeypatch, shop,
                                                       conn):
    for agg in ("MAX(o.amount)", "MIN(o.amount)", "COUNT(*)"):
        sql = (f"SELECT o.id, {agg} OVER (PARTITION BY o.user_id) AS a "
               "FROM orders o JOIN order_items i ON i.order_id = o.id")
        (f,) = fanout(sql, monkeypatch, shop, conn)
        assert f["status"] == "not_applicable"
        assert f["why"] == "no SUM, AVG or COUNT over a table's column"


def test_window_with_filter_clause(monkeypatch, shop, conn):
    sql = ("SELECT o.id, SUM(o.amount) FILTER (WHERE o.status = 'paid') "
           "OVER (PARTITION BY o.user_id) AS paid FROM orders o "
           "JOIN order_items i ON i.order_id = o.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"


def test_two_windows_on_one_table_get_one_finding_each(monkeypatch, shop,
                                                       conn):
    sql = ("SELECT o.id, SUM(o.amount) OVER (PARTITION BY o.user_id) AS a, "
           "AVG(o.amount) OVER (PARTITION BY o.user_id) AS b, "
           "SUM(o.amount) OVER () AS c FROM orders o "
           "JOIN order_items i ON i.order_id = o.id")
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [(f["status"], f["metrics"]["window"]) for f in fs] == [
        ("fail", "PARTITION BY o.user_id"), ("fail", "OVER ()")]
    assert "SUM over orders (a window, PARTITION BY o.user_id) counts" \
        in fs[0]["why"]
    assert "AVG over orders (a window, PARTITION BY o.user_id) is weighted" \
        in fs[0]["why"]


def test_quoted_names_in_a_window(monkeypatch, shop, conn):
    sql = ('SELECT "o"."id", AVG("o"."amount") OVER (PARTITION BY '
           '"o"."user_id") AS "A" FROM "orders" AS "o" JOIN "order_items" '
           'AS "i" ON "i"."order_id" = "o"."id"')
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and f["metrics"]["table"] == "orders"


def test_window_count_of_a_picked_row_counts_joined_rows(monkeypatch, shop,
                                                         conn):
    # The WHERE picks one user: COUNT(u.id) OVER () is her number of orders
    sql = ("SELECT o.id, COUNT(u.id) OVER () AS n FROM users u "
           "JOIN orders o ON o.user_id = u.id WHERE u.name = 'Ann'")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass", f
    assert f["metrics"]["counts_joined_rows"] == "one row picked"
    # without the pin it stays a finding, and the fix isn't COUNT(DISTINCT)
    sql = ("SELECT o.id, COUNT(u.id) OVER (PARTITION BY u.country) AS n "
           "FROM users u JOIN orders o ON o.user_id = u.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"
    assert "DISTINCT" not in f["fix"]


def test_window_count_partitioned_by_its_key_counts_joined_rows(
        monkeypatch, shop, conn):
    # like GROUP BY u.id: each partition is one user, so COUNT(u.id) is
    # her number of orders
    sql = ("SELECT o.id, COUNT(u.id) OVER (PARTITION BY u.id) AS n "
           "FROM users u JOIN orders o ON o.user_id = u.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass", f
    assert f["metrics"]["counts_joined_rows"] == "grouped by its key"
    assert f["why"] == (
        "users rows repeat after the join (6 joined rows for 4 distinct users "
        "(id) per partition) and COUNT(u.id) counts joined rows, one per "
        "orders row (each partition is one users row)")
    # a SUM partitioned the same way is still a finding
    sql = ("SELECT o.id, SUM(u.active) OVER (PARTITION BY u.id) AS n "
           "FROM users u JOIN orders o ON o.user_id = u.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"


def test_unparseable_query_says_so(monkeypatch, shop):
    from truequery import resultcheck as RC
    shape = RC.parse_shape("SELECT SUM(x) OVER (PARTITION BY FROM", "duckdb")
    (f,) = RC.check_fanout(shape, None, {}, "t", "c")
    assert f.status == "not_applicable" and "couldn't be parsed" in f.why


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite", "duckdb"])
def test_window_counting_query_per_dialect(dialect):
    """The counting query for a window measure groups by the PARTITION BY
    list, drops the window itself, and is read-only SQL in the dialect."""
    import sqlglot

    from truequery import resultcheck as RC
    from truequery.adapters import sql_gate
    sql = ("SELECT m.status, AVG(i.mem) OVER (PARTITION BY m.status) AS a "
           "FROM machines m JOIN inst i ON i.uuid = m.inst_uuid "
           "JOIN settings s ON s.inst_uuid = i.uuid")
    shape = RC.parse_shape(sql, dialect)
    measures, problem, notes = RC._all_measures(shape)
    assert problem is None and notes == []
    ((alias, _, window),) = measures
    text = RC.fanout_sql(shape, alias, ("uuid",), dialect, window)
    assert "OVER" not in text.upper() and "_tq_g0" in text
    assert sql_gate.check_readonly(text, dialect).ok, text
    sqlglot.parse_one(text, read=dialect)


def test_cli_prints_the_window_finding(monkeypatch, shop):
    code, out, _ = run_cli(["verify", "--sql", WINDOW_SQL, "--connection",
                            "lite"], monkeypatch, shop)
    assert code == 1
    assert "AVG over inst (a window, PARTITION BY m.status)" in out


# -- 2. aggregates in CTEs, derived tables and set-operation branches -------------
CTE_SQL = ("WITH st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id) "
           "SELECT u.name, st.rev FROM users u JOIN st ON st.user_id = u.id")


def test_aggregate_in_a_cte_is_measured(monkeypatch, shop, conn):
    (f,) = fanout(CTE_SQL, monkeypatch, shop, conn)
    assert f["status"] == "fail", f
    assert f["metrics"]["scope"] == "the CTE `st`"
    assert f["metrics"]["table"] == "orders"
    assert f["metrics"]["joined_rows"] == 9 and f["metrics"]["distinct_keys"] == 6
    assert f["why"].startswith("orders rows repeat after the join in the CTE "
                               "`st`: 9 joined rows for 6 distinct orders (id) "
                               "per group")


def test_aggregate_in_a_derived_table_is_measured(monkeypatch, shop, conn):
    sql = ("SELECT u.name, d.rev FROM users u JOIN (SELECT o.user_id, "
           "SUM(o.amount) AS rev FROM orders o JOIN order_items i "
           "ON i.order_id = o.id GROUP BY o.user_id) d ON d.user_id = u.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"
    assert f["metrics"]["scope"] == "the derived table `d`"
    assert "after the join in the derived table `d`:" in f["why"]


def test_fixed_cte_passes_and_names_its_scope(monkeypatch, shop, conn):
    sql = ("WITH st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN users u ON u.id = o.user_id GROUP BY o.user_id) "
           "SELECT st.rev FROM st")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass"
    assert f["why"] == "no fan-out on orders in the CTE `st`"


def test_union_all_one_branch_checkable_one_not(monkeypatch, shop, conn):
    sql = ("SELECT 'paid' AS k, SUM(o.amount) AS v FROM orders o "
           "JOIN order_items i ON i.order_id = o.id WHERE o.status = 'paid' "
           "UNION ALL SELECT 'clicks', COUNT(r.page) FROM users u "
           "JOIN raw_clicks r ON r.user_id = u.id")
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [(f["status"], f["metrics"]["scope"]) for f in fs] == [
        ("fail", "the first UNION branch"),
        ("not_applicable", "the second UNION branch")]
    assert fs[1]["why"] == ("no confirmed key for raw_clicks (in the second "
                            "UNION branch)")


def test_set_operation_without_a_measured_branch(monkeypatch, shop, conn):
    sql = ("SELECT o.id FROM orders o JOIN order_items i ON i.order_id = o.id "
           "UNION SELECT id FROM users")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "not_applicable"
    assert f["why"] == ("no SELECT in it (set-operation branch, CTE or derived "
                        "table) has both a join and an aggregate")


def test_cte_used_twice_is_one_scope(monkeypatch, shop, conn):
    sql = ("WITH st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id) "
           "SELECT a.user_id, b.rev FROM st a JOIN st b ON a.user_id = b.user_id")
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [(f["status"], f["metrics"].get("scope")) for f in fs] == [
        ("fail", "the CTE `st`")]


def test_cte_reading_an_earlier_cte_carries_it(monkeypatch, shop, conn):
    sql = ("WITH items AS (SELECT order_id, sku FROM order_items), "
           "st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN items i ON i.order_id = o.id GROUP BY o.user_id) "
           "SELECT u.name, st.rev FROM users u JOIN st ON st.user_id = u.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and f["metrics"]["scope"] == "the CTE `st`"
    assert f["metrics"]["joined_rows"] == 9


def test_derived_table_inside_a_cte(monkeypatch, shop, conn):
    sql = ("WITH st AS (SELECT d.user_id, d.rev FROM (SELECT o.user_id, "
           "SUM(o.amount) AS rev FROM orders o JOIN order_items i "
           "ON i.order_id = o.id GROUP BY o.user_id) d) SELECT * FROM st")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"
    assert f["metrics"]["scope"] == "the derived table `d` in the CTE `st`"


def test_main_query_first_then_scopes(monkeypatch, shop, conn):
    sql = ("WITH st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id) "
           "SELECT u.country, SUM(st.rev) AS rev, COUNT(o.id) AS n "
           "FROM users u JOIN st ON st.user_id = u.id "
           "JOIN orders o ON o.user_id = u.id GROUP BY u.country")
    fs = fanout(sql, monkeypatch, shop, conn)
    scopes = [f["metrics"].get("scope") for f in fs]
    assert scopes[-1] == "the CTE `st`" and "the main query" in scopes
    assert scopes.index("the main query") < scopes.index("the CTE `st`")
    main = [f for f in fs if f["metrics"]["scope"] == "the main query"]
    # st is a CTE, so the main query's SUM over it has no key
    # with other SELECTs measured too, the main query's lines say so
    assert any(f["why"] == "st is a CTE or subquery, so it has no confirmed "
               "key (in the main query)" for f in main)
    assert any(f["why"] == "no fan-out on orders in the main query"
               for f in main)


def test_at_most_four_scopes(monkeypatch, shop, conn):
    cte = ("c{n} AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id)")
    sql = ("WITH " + ", ".join(cte.format(n=n) for n in range(1, 7))
           + " SELECT c1.user_id, " + ", ".join(
               f"c{n}.rev AS r{n}" for n in range(1, 7)) + " FROM c1 "
           + " ".join(f"JOIN c{n} ON c{n}.user_id = c1.user_id"
                      for n in range(2, 7)))
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [f["status"] for f in fs] == ["fail"] * 4 + ["not_applicable"]
    assert [f["metrics"].get("scope") for f in fs[:4]] == [
        "the CTE `c1`", "the CTE `c2`", "the CTE `c3`", "the CTE `c4`"]
    assert fs[4]["why"] == ("2 more scopes not checked: limit of 4 (the CTE "
                            "`c5`, the CTE `c6`)")
    assert fs[4]["metrics"]["scopes_not_checked"] == ["the CTE `c5`",
                                                      "the CTE `c6`"]


def test_counted_rows_settled_inside_a_cte(monkeypatch, shop, conn):
    sql = ("WITH c AS (SELECT u.id, COUNT(u.id) AS n FROM users u "
           "JOIN orders o ON o.user_id = u.id GROUP BY u.id) SELECT c.n FROM c")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass", f
    assert f["metrics"]["counts_joined_rows"] == "grouped by its key"
    assert f["metrics"]["scope"] == "the CTE `c`"
    assert f["why"].startswith("users rows repeat after the join in the CTE "
                               "`c` (")


def test_final_result_checks_stay_on_the_main_query(monkeypatch, shop, conn):
    # an inner join that matches nothing empties the answer, without
    # narrowing st (it joins on st's group column)
    sql = CTE_SQL + " JOIN orders o ON o.id = -st.user_id"
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = [f for f in by_rule(doc, "result/join-fanout")
            if f["metrics"]["scope"] == "the CTE `st`"]
    assert f["status"] == "fail", f
    (e,) = by_rule(doc, "result/empty-result")
    assert e["status"] == "fail" and "scope" not in e["metrics"]


def test_final_result_filter_leaves_the_cte_unchecked(monkeypatch, shop, conn):
    # (a WHERE on st.rev alone keeps st measured: round 4)
    sql = CTE_SQL + " WHERE u.name = 'nobody'"
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "not_applicable"
    assert f["why"] == ("the outer query keeps only some of its rows (in the "
                        "CTE `st`)")


def test_quoted_cte_name(monkeypatch, shop, conn):
    sql = CTE_SQL.replace("WITH st AS", 'WITH "St" AS').replace(
        "JOIN st ON st.user_id", 'JOIN "St" AS st ON st.user_id')
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and f["metrics"]["scope"] == "the CTE `St`"


def test_window_measure_inside_a_cte(monkeypatch, shop, conn):
    sql = ("WITH w AS (" + WINDOW_SQL + ") SELECT DISTINCT status, avg_mem "
           "FROM w")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and f["metrics"]["scope"] == "the CTE `w`"
    assert f["metrics"]["window"] == "PARTITION BY m.status"


def test_correlated_derived_table_is_not_run_on_its_own(monkeypatch, shop):
    # DuckDB reads a derived table beside u as a LATERAL one
    sql = ("SELECT u.name, d.rev FROM users u, (SELECT SUM(o.amount) AS rev "
           "FROM orders o JOIN order_items i ON i.order_id = o.id "
           "WHERE o.user_id = u.id) d")
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "not_applicable"
    assert f["why"] == ("it reads u.id, a column from outside it, so it can't "
                        "run on its own (in the derived table `d`)")


def test_lateral_join_is_named_as_not_checked(monkeypatch, shop):
    sql = ("SELECT u.name, d.rev FROM users u JOIN LATERAL (SELECT "
           "SUM(o.amount) AS rev FROM orders o JOIN order_items i "
           "ON i.order_id = o.id WHERE o.user_id = u.id) d ON TRUE")
    fs = fanout(sql, monkeypatch, shop, "duck")
    assert [f["status"] for f in fs] == ["not_applicable"]
    assert fs[0]["why"] == ("it is a LATERAL subquery, which reads the outer "
                            "query's rows, so it can't run on its own (in the "
                            "LATERAL subquery `d`)")


def test_budget_is_shared_across_scopes(monkeypatch, shop, conn):
    from truequery import resultcheck as RC
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (1,))
    sql = ("WITH st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id), "
           "s2 AS (SELECT o.user_id, AVG(o.amount) AS a FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id) "
           "SELECT st.rev, s2.a FROM st JOIN s2 ON s2.user_id = st.user_id")
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    fs = by_rule(doc, "result/join-fanout")
    # the final-result checks ran first and took the one query: both
    # scopes say why they weren't measured, each naming itself
    assert [f["status"] for f in fs] == ["not_verified", "not_verified"]
    assert all("budget of 1 extra query" in f["why"] for f in fs)
    assert fs[0]["why"].endswith("(in the CTE `st`)")
    assert fs[1]["why"].endswith("(in the CTE `s2`)")
    assert doc["evidence_record"]["probes"]["probes"] <= 1


@pytest.mark.parametrize("sql,labels", [
    ("SELECT a.k, COUNT(b.x) FROM a JOIN b ON b.id = a.id GROUP BY a.k "
     "EXCEPT SELECT a.k, SUM(c.x) FROM a JOIN c ON c.id = a.id GROUP BY a.k",
     ["the first EXCEPT branch", "the second EXCEPT branch"]),
    ("SELECT SUM(b.x) FROM a JOIN b ON b.id = a.id UNION SELECT 1 FROM a "
     "INTERSECT SELECT COUNT(c.x) FROM a JOIN c ON c.id = a.id",
     ["the first set-operation branch", "the third set-operation branch"]),
    ("SELECT * FROM (SELECT SUM(b.x) AS s FROM a JOIN b ON b.id = a.id "
     "UNION ALL SELECT SUM(c.x) FROM a JOIN c ON c.id = a.id) u",
     ["the first UNION branch in the derived table `u`",
      "the second UNION branch in the derived table `u`"]),
    ("WITH x AS (SELECT a.k, SUM(b.x) AS s FROM a JOIN b ON b.id = a.id "
     "GROUP BY a.k), y AS (SELECT * FROM x) SELECT y.k, COUNT(b.x) FROM y "
     "JOIN b ON b.k = y.k GROUP BY y.k",
     ["", "the CTE `x`"]),
    # subqueries in WHERE and in the SELECT list aren't scopes
    ("SELECT a.k FROM a WHERE a.v > (SELECT SUM(b.x) FROM b JOIN c "
     "ON c.id = b.id)", []),
])
@pytest.mark.parametrize("dialect", ["postgres", "mysql", "duckdb", "sqlite"])
def test_scope_labels(sql, labels, dialect):
    from truequery import resultcheck as RC
    shape = RC.parse_shape(sql, dialect)
    assert [s.label for s in RC.fanout_scopes(shape, dialect)] == labels


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite", "duckdb"])
def test_scope_counting_query_carries_outer_ctes(dialect):
    """A scope's counting query is read-only SQL in the dialect, with the
    outer CTEs it reads (and only those) carried in its WITH."""
    import sqlglot

    from truequery import resultcheck as RC
    from truequery.adapters import sql_gate
    sql = ("WITH items AS (SELECT order_id, sku FROM order_items), "
           "unused AS (SELECT 1 AS x), "
           "st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN items i ON i.order_id = o.id GROUP BY o.user_id) "
           "SELECT u.name, d.n, d.r FROM users u JOIN (SELECT st.user_id, "
           "COUNT(o.id) AS n, SUM(st.rev) AS r FROM st JOIN orders o "
           "ON o.user_id = st.user_id GROUP BY st.user_id) d "
           "ON d.user_id = u.id")
    shape = RC.parse_shape(sql, dialect)
    scopes = RC.fanout_scopes(shape, dialect)
    assert [s.label for s in scopes] == ["the CTE `st`",
                                         "the derived table `d`"]
    st, d = scopes
    assert [c.alias_or_name for c in st.ctes] == ["items"]
    # d reads st, which reads items: both, in order; never `unused`
    assert [c.alias_or_name for c in d.ctes] == ["items", "st"]
    for scope, alias in ((st, "o"), (d, "o")):
        assert scope.unsupported is None
        text = RC.fanout_sql(scope, alias, ("id",), dialect)
        assert "unused" not in text
        assert sql_gate.check_readonly(text, dialect).ok, text
        sqlglot.parse_one(text, read=dialect)


@pytest.mark.parametrize("sql,why", [
    ("SELECT * FROM (WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 "
     "FROM r WHERE n < 3) SELECT a.k, SUM(b.x) FROM a JOIN b ON b.id = a.id "
     "JOIN r ON r.n = a.n GROUP BY a.k) d",
     "it is part of or reads a recursive CTE"),
    ("WITH x AS (SELECT 1 AS k) SELECT * FROM (WITH x AS (SELECT 2 AS k) "
     "SELECT x.k, SUM(b.v) FROM x JOIN b ON b.k = x.k GROUP BY x.k) d",
     "a CTE name is defined twice in the query"),
    ("SELECT * FROM (SELECT a.k, (SELECT MAX(c.v) FROM c) AS m, SUM(b.x) "
     "FROM a JOIN b ON b.id = a.id GROUP BY a.k) d",
     "it has a subquery in the SELECT list"),
])
def test_scopes_that_cannot_run_on_their_own(sql, why):
    from truequery import resultcheck as RC
    shape = RC.parse_shape(sql, "postgres")
    (scope,) = RC.fanout_scopes(shape, "postgres")
    assert scope.unsupported == why
    (f,) = RC.check_fanout(shape, type("R", (), {"dialect": "postgres"})(),
                           {}, "t", "c")
    assert f.status == "not_applicable"
    assert f.why == f"{why} (in the derived table `d`)"


def test_cli_prints_the_scope(monkeypatch, shop):
    code, out, _ = run_cli(["verify", "--sql", CTE_SQL, "--connection",
                            "lite"], monkeypatch, shop)
    assert code == 1
    assert "orders rows repeat after the join in the CTE `st`:" in out


# -- review round 1 -------------------------------------------------------------------
def test_cte_reading_a_later_cte_is_not_checked(monkeypatch, shop, conn):
    # SQLite reads the later CTE order_items (one row per order); DuckDB
    # reads the table. No counting query can be sure to match: not checked.
    sql = ("WITH a AS (SELECT o.user_id, SUM(o.amount) AS s FROM orders o "
           "JOIN order_items oi ON oi.order_id = o.id GROUP BY o.user_id), "
           "order_items AS (SELECT order_id, MIN(sku) AS sku FROM "
           "main.order_items GROUP BY order_id) SELECT * FROM a")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "not_applicable", f
    assert f["why"] == ("it reads order_items, a CTE it can't carry (defined "
                        "after it), so it can't run on its own (in the CTE `a`)")


def test_scopes_run_after_the_final_result_checks(monkeypatch, shop, conn):
    from truequery import resultcheck as RC
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (3,))
    sql = ("WITH st AS (SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id), "
           "s2 AS (SELECT o.user_id, AVG(o.amount) AS a FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id) "
           "SELECT st.rev, s2.a FROM st JOIN s2 ON s2.user_id = st.user_id "
           "JOIN orders o ON o.id = -st.user_id")
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (e,) = by_rule(doc, "result/empty-result")
    assert e["status"] == "fail", e      # got its queries first
    fs = by_rule(doc, "result/join-fanout")
    assert [f["status"] for f in fs][-1] == "not_verified"
    assert "budget of 3 extra queries" in fs[-1]["why"]
    # the fan-out findings still come first, the main query's before the rest
    assert doc["result_checks"][0]["rule"] == "result/join-fanout"


def test_a_very_long_union_does_not_crash(monkeypatch, shop):
    branch = ("SELECT o.user_id, SUM(o.amount) AS s FROM orders o "
              "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id")
    code, doc, err = q(" UNION ALL ".join([branch] * 1500), monkeypatch, shop,
                       "duck")
    assert code == 1, err
    fs = by_rule(doc, "result/join-fanout")
    assert [f["status"] for f in fs] == ["fail"] * 4 + ["not_applicable"]
    assert fs[3]["metrics"]["scope"] == "the fourth UNION branch"
    assert fs[4]["why"] == ("1496 more scopes not checked: limit of 4 (the "
                            "fifth UNION branch, the sixth UNION branch, the "
                            "seventh UNION branch and 1493 more)")
    assert fs[4]["metrics"]["scopes_not_checked"][-1] == \
        "UNION branch number 1500"


@pytest.mark.parametrize("sql", [
    "SELECT o.id, i.sku, AVG(o.amount) OVER (PARTITION BY o.id) AS a "
    "FROM orders o JOIN order_items i ON i.order_id = o.id",
    "SELECT o.id, AVG(o.amount) AS a FROM orders o "
    "JOIN order_items i ON i.order_id = o.id GROUP BY o.id",
])
def test_avg_within_one_row_of_the_table_passes(monkeypatch, shop, conn, sql):
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass", f
    assert f["metrics"]["avg_within_key"] is True
    assert "AVG over it is that row's value" in f["why"]


def test_sum_within_one_row_of_the_table_still_fires(monkeypatch, shop, conn):
    sql = ("SELECT o.id, SUM(o.amount) AS s, AVG(o.amount) AS a FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"
    assert "SUM over orders counts" in f["why"] and "AVG" not in f["why"]


def test_unknown_function_keeps_windows_unmeasured(monkeypatch, shop):
    # total() is SQLite's own aggregate: the query is one group
    sql = ("SELECT total(s.k) AS t, SUM(i.mem) OVER () AS w FROM inst i "
           "JOIN settings s ON s.inst_uuid = i.uuid")
    fs = fanout(sql, monkeypatch, shop, "lite")
    assert [f["status"] for f in fs] == ["not_applicable"], fs
    assert "a function TrueQuery doesn't know" in fs[0]["why"]


def test_avg_pass_needs_a_key_the_database_enforces(tmp_path, monkeypatch):
    # raw_clicks' declared key repeats in the data: grouping by it proves
    # nothing, so AVG over it is measured as before
    shop = make_shop(tmp_path, duck=False, default="lite")
    (shop / "contracts").mkdir()
    (shop / "contracts" / "raw_clicks.yaml").write_text(
        "version: 2\ndataset: raw_clicks\ntable: raw_clicks\n"
        "keys: [[user_id, page, ts]]\ngrain: one row per click\ncolumns:\n"
        "  user_id: {type: integer}\n  page: {type: string}\n"
        "  ts: {type: string}\n", encoding="utf-8")
    sql = ("SELECT r.user_id, r.page, r.ts, AVG(r.user_id) AS a FROM users u "
           "JOIN raw_clicks r ON r.user_id = u.id "
           "GROUP BY r.user_id, r.page, r.ts")
    (f,) = fanout(sql, monkeypatch, shop, "lite")
    assert f["status"] == "fail", f
    assert "avg_within_key" not in f["metrics"]


def test_unknown_aggregate_in_having_keeps_windows_unmeasured():
    from truequery import resultcheck as RC
    shape = RC.parse_shape(
        "SELECT SUM(i.mem) OVER () AS w FROM inst i JOIN settings s "
        "ON s.inst_uuid = i.uuid HAVING total(s.k) >= 0", "sqlite")
    measures, problem, notes = RC._all_measures(shape)
    assert measures == [] and notes == [RC.UNKNOWN_WINDOW]


# -- fix round 1: STDDEV and VARIANCE are weighted like AVG ---------------------------
# SQLite has none of them built in: live on DuckDB, parse-level elsewhere.
SPREAD_JOIN = ("FROM machines m JOIN inst i ON i.uuid = m.inst_uuid "
               "JOIN settings s ON s.inst_uuid = i.uuid")


@pytest.mark.parametrize("fn,name", [
    ("STDDEV", "STDDEV"), ("STDDEV_SAMP", "STDDEV_SAMP"),
    ("STDDEV_POP", "STDDEV_POP"), ("VARIANCE", "VARIANCE"),
    ("VAR_SAMP", "VARIANCE"), ("VAR_POP", "VAR_POP"),
])
def test_spread_grouped_is_measured_like_avg(monkeypatch, shop, fn, name):
    sql = f"SELECT m.status, {fn}(i.mem) AS sd {SPREAD_JOIN} GROUP BY m.status"
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "fail", f
    assert f["metrics"]["joined_rows"] == 7 and f["metrics"]["distinct_keys"] == 3
    assert f"{name} over inst is weighted toward the repeated rows" in f["why"]
    assert "DISTINCT" not in f["fix"] and "pre-aggregate" in f["fix"]


def test_spread_whole_partition_window(monkeypatch, shop):
    sql = (f"SELECT m.status, STDDEV(i.mem) OVER (PARTITION BY m.status) AS sd, "
           f"m.id, s.k {SPREAD_JOIN}")
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "fail", f
    assert f["metrics"]["window"] == "PARTITION BY m.status"
    assert ("STDDEV over inst (a window, PARTITION BY m.status) is weighted "
            "toward the repeated rows") in f["why"]
    assert "DISTINCT" not in f["fix"]


def test_spread_beside_avg_and_sum(monkeypatch, shop):
    sql = (f"SELECT m.status, SUM(i.mem) AS t, AVG(i.mem) AS a, "
           f"VAR_POP(i.mem) AS v {SPREAD_JOIN} GROUP BY m.status")
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "fail"
    assert ("SUM over inst counts some inst more than once; AVG and VAR_POP "
            "over inst are weighted toward the repeated rows") in f["why"]


def test_spread_on_the_side_that_does_not_repeat_passes(monkeypatch, shop):
    sql = ("SELECT o.user_id, STDDEV(i.qty) AS sd FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id")
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "pass", f


def test_running_spread_window_is_not_measured(monkeypatch, shop):
    sql = (f"SELECT m.id, STDDEV(i.mem) OVER (ORDER BY m.id) AS sd "
           f"{SPREAD_JOIN}")
    fs = fanout(sql, monkeypatch, shop, "duck")
    assert [f["status"] for f in fs] == ["not_applicable"]
    assert "a running or framed window aggregate" in fs[0]["why"]


def test_spread_within_one_row_of_the_table_is_still_measured(monkeypatch,
                                                              shop):
    # Unlike AVG, STDDEV_SAMP of one row is NULL but of its repeats 0: the
    # repeats change it, so grouping by the key proves nothing here.
    sql = ("SELECT o.id, STDDEV_SAMP(o.amount) AS sd FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.id")
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "fail", f
    assert "avg_within_key" not in f["metrics"]


def test_spread_alone_makes_the_query_grouped():
    from truequery import resultcheck as RC
    shape = RC.parse_shape(
        "SELECT STDDEV(i.mem) AS sd FROM inst i JOIN settings s "
        "ON s.inst_uuid = i.uuid", "duckdb")
    assert shape.aggregate
    measures, problem, _ = RC._all_measures(shape)
    assert problem is None
    assert [type(a).__name__ for _, a, _ in measures] == ["Stddev"]


@pytest.mark.parametrize("dialect,fn,name", [
    ("mysql", "STD", "STD"),
    ("tsql", "STDEV", "STDDEV"), ("tsql", "STDEVP", "STDEVP"),
    ("tsql", "VAR", "VAR"), ("tsql", "VARP", "VARP"),
    ("snowflake", "STDDEV_SAMP", "STDDEV"),
    ("bigquery", "VARIANCE", "VARIANCE"),
])
def test_spread_dialect_spellings_are_measured(dialect, fn, name):
    from truequery import resultcheck as RC
    shape = RC.parse_shape(
        f"SELECT m.status, {fn}(i.mem) AS sd FROM machines m JOIN inst i "
        "ON i.uuid = m.inst_uuid GROUP BY m.status", dialect)
    measures, problem, _ = RC._all_measures(shape)
    assert problem is None, problem
    assert [(al, RC._agg_name(a)) for al, a, _ in measures] == [("i", name)]
    effect = RC._agg_effect([(al, a) for al, a, _ in measures], "i", "inst")
    assert effect == f"{name} over inst is weighted toward the repeated rows"


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite", "mysql"])
def test_var_named_function_elsewhere_is_not_a_spread(dialect):
    # VAR(x) is T-SQL's variance; elsewhere it may be a user's own function.
    from truequery import resultcheck as RC
    shape = RC.parse_shape(
        "SELECT m.status, VAR(i.mem) AS v FROM machines m JOIN inst i "
        "ON i.uuid = m.inst_uuid", dialect)
    measures, _, _ = RC._all_measures(shape)
    assert measures == []


def test_mysql_std_counting_query_is_built():
    from truequery import resultcheck as RC
    shape = RC.parse_shape(
        "SELECT m.status, STD(i.mem) AS sd FROM machines m JOIN inst i "
        "ON i.uuid = m.inst_uuid JOIN settings s ON s.inst_uuid = i.uuid "
        "GROUP BY m.status", "mysql")
    sql = RC.fanout_sql(shape, "i", ["uuid"], "mysql")
    assert "COUNT(" in sql and "STD(" not in sql


# -- fix round 2 ---------------------------------------------------------------------
NARROWED = "the outer query keeps only some of its rows"
UNUSED = "its total isn't used in the answer"
RC_UNFOLLOWED = "TrueQuery can't follow its total to the answer"
PER_USER = ("SELECT o.user_id, SUM(o.amount) AS rev FROM orders o "
            "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id")


def _reach(sql, dialect="duckdb"):
    """(label, unsupported) for each scope but the main query."""
    from truequery import resultcheck as RC
    shape = RC.parse_shape(sql, dialect)
    return [(s.label, s.unsupported) for s in RC.fanout_scopes(shape, dialect)
            if s is not shape]


# B2: a scope is measured only when its total reaches the answer over all
# of its rows.
def test_outer_filter_on_one_entity_is_not_a_finding(monkeypatch, shop, conn):
    sql = ("WITH pu AS (SELECT u.id, SUM(o.amount) AS s FROM users u "
           "JOIN orders o ON o.user_id = u.id JOIN order_items i "
           "ON i.order_id = o.id GROUP BY u.id) SELECT s FROM pu WHERE id = 3")
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    fs = by_rule(doc, "result/join-fanout")
    assert [f["status"] for f in fs] == ["not_applicable"], fs
    assert fs[0]["why"] == f"{NARROWED} (in the CTE `pu`)"
    assert code == 0


def test_aggregate_nobody_reads_is_not_a_finding(monkeypatch, shop, conn):
    sql = f"SELECT x.user_id FROM ({PER_USER}) x"
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "not_applicable", f
    assert f["why"] == f"{UNUSED} (in the derived table `x`)"
    assert code == 0


def test_unused_cte_is_not_a_finding(monkeypatch, shop, conn):
    sql = f"WITH junk AS ({PER_USER}) SELECT COUNT(*) AS n FROM users"
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "not_applicable", f
    assert f["why"] == f"{UNUSED} (in the CTE `junk`)"
    assert code == 0


def test_two_ctes_joined_on_their_group_still_fire(monkeypatch, shop, conn):
    sql = (f"WITH a AS ({PER_USER}), b AS (SELECT o.user_id, AVG(o.amount) "
           "AS av FROM orders o JOIN order_items i ON i.order_id = o.id "
           "GROUP BY o.user_id) SELECT a.user_id, a.rev, b.av FROM a "
           "JOIN b ON a.user_id = b.user_id")
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [(f["status"], f["metrics"]["scope"]) for f in fs] == [
        ("fail", "the CTE `a`"), ("fail", "the CTE `b`")], fs


def test_left_join_on_the_group_and_a_cte_chain_still_fire(monkeypatch, shop,
                                                            conn):
    sql = (f"WITH st AS ({PER_USER}), s2 AS (SELECT st.user_id, st.rev * 2 "
           "AS r2 FROM st) SELECT u.name, s2.r2 FROM users u "
           "LEFT JOIN s2 ON s2.user_id = u.id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and f["metrics"]["scope"] == "the CTE `st`"


@pytest.mark.parametrize("tail,why", [
    # ordered by the total itself: every group's total decides (round 4)
    (" ORDER BY st.rev DESC LIMIT 1", None),
    (" ORDER BY st.rev OFFSET 2", None),
    (" WHERE u.name = 'Cy'", NARROWED),
    (" ORDER BY u.name LIMIT 1", NARROWED),
    (" LIMIT 1", NARROWED),
])
def test_main_query_narrowing_the_scope(tail, why):
    sql = ("WITH st AS (" + PER_USER + ") SELECT u.name, st.rev FROM users u "
           "JOIN st ON st.user_id = u.id" + tail)
    assert _reach(sql) == [("the CTE `st`", why)]


@pytest.mark.parametrize("sql,why", [
    # an enclosing SELECT with HAVING, QUALIFY or DISTINCT ON on more than
    # the total
    (f"SELECT d.user_id, SUM(d.rev) AS r FROM ({PER_USER}) d "
     "GROUP BY d.user_id HAVING d.user_id > 2", NARROWED),
    (f"SELECT d.user_id, d.rev FROM ({PER_USER}) d "
     "QUALIFY ROW_NUMBER() OVER (PARTITION BY d.user_id ORDER BY d.rev) = 1",
     NARROWED),
    (f"SELECT DISTINCT ON (d.user_id) d.user_id, d.rev FROM ({PER_USER}) d",
     NARROWED),
    # a join of the scope on something other than its group columns
    (f"SELECT u.name, d.rev FROM users u JOIN ({PER_USER}) d "
     "ON d.rev > u.id", NARROWED),
    (f"SELECT u.name, d.rev FROM users u JOIN ({PER_USER}) d "
     "ON d.user_id = u.id AND d.rev > 10", NARROWED),
    (f"SELECT u.name, d.rev FROM users u, ({PER_USER}) d", NARROWED),
    (f"SELECT d.rev FROM ({PER_USER}) d SEMI JOIN users u "
     "ON u.id = d.user_id", NARROWED),
    # a WHERE inside a CTE between the scope and the answer
    (f"WITH st AS ({PER_USER}), s2 AS (SELECT st.rev FROM st "
     "WHERE st.user_id = 3) SELECT s2.rev FROM s2", NARROWED),
    # read only to filter, or not at all
    (f"WITH st AS ({PER_USER}) SELECT u.name FROM users u "
     "JOIN st ON st.user_id = u.id", UNUSED),
    (f"WITH st AS ({PER_USER}) SELECT u.name FROM users u "
     "WHERE u.id IN (SELECT st.user_id FROM st)", UNUSED),
    (f"WITH st AS ({PER_USER}), s2 AS (SELECT st.user_id FROM st) "
     "SELECT s2.user_id FROM s2", UNUSED),
])
def test_scopes_whose_total_does_not_reach_the_answer(sql, why):
    ((_, got),) = _reach(sql)
    assert got == why, sql


@pytest.mark.parametrize("sql", [
    f"SELECT * FROM ({PER_USER}) d",
    f"SELECT d.* FROM ({PER_USER}) d",
    f"SELECT u.name, d.rev FROM users u JOIN ({PER_USER}) d "
    "ON d.user_id = u.id",
    f"SELECT u.name, d.rev FROM users u JOIN ({PER_USER}) d "
    "USING (user_id)",
    f"SELECT u.name, d.rev FROM users u LEFT JOIN ({PER_USER}) d "
    "ON u.id = d.user_id",
    # the scope is the FROM source; another table joins it
    f"SELECT d.rev, u.name FROM ({PER_USER}) d JOIN users u "
    "ON u.id = d.user_id",
    # re-aggregated, or in an expression
    f"SELECT SUM(d.rev) AS total FROM ({PER_USER}) d",
    f"SELECT d.user_id, d.rev / 100.0 AS k FROM ({PER_USER}) d",
    # a column list renames it
    f"WITH st(uid, r) AS ({PER_USER}) SELECT u.name, st.r FROM users u "
    "JOIN st ON st.uid = u.id",
    # a CTE read through another, and through DISTINCT (not DISTINCT ON)
    f"WITH st AS ({PER_USER}), s2 AS (SELECT * FROM st) "
    "SELECT DISTINCT s2.rev FROM s2",
    # the preserved side of a RIGHT or FULL join (round 4)
    f"SELECT u.name, d.rev FROM users u RIGHT JOIN ({PER_USER}) d "
    "ON d.user_id = u.id",
    f"SELECT u.name, d.rev FROM users u FULL JOIN ({PER_USER}) d "
    "ON d.user_id = u.id",
    # a UNION ALL branch, and a UNION inside a derived table
    f"{PER_USER} UNION ALL SELECT 0, 0",
    f"SELECT * FROM ({PER_USER} UNION SELECT 0, 0) u",
])
def test_scopes_whose_total_reaches_the_answer(sql):
    ((_, got),) = _reach(sql)
    assert got is None, sql


@pytest.mark.parametrize("sql", [
    f"{PER_USER} INTERSECT SELECT 1, 1",
    f"{PER_USER} EXCEPT SELECT 1, 1",
    f"({PER_USER} UNION ALL SELECT 0, 0) LIMIT 3",
])
def test_set_operations_that_drop_rows(sql):
    got = _reach(sql)
    assert got[0][1] == NARROWED, got


# F1: the not-checked line names at most 3 scopes, by their innermost name.
def test_more_scopes_line_names_three(monkeypatch, shop, conn):
    names = [f"c{n}" for n in range(1, 9)]
    sql = ("WITH " + ", ".join(f"{n} AS ({PER_USER})" for n in names)
           + " SELECT c1.user_id, " + ", ".join(f"{n}.rev AS {n}" for n in names)
           + " FROM c1 " + " ".join(f"JOIN {n} ON {n}.user_id = c1.user_id"
                                    for n in names[1:]))
    fs = fanout(sql, monkeypatch, shop, conn)
    assert [f["status"] for f in fs] == ["fail"] * 4 + ["not_applicable"]
    assert fs[4]["why"] == ("4 more scopes not checked: limit of 4 (the CTE "
                            "`c5`, the CTE `c6`, the CTE `c7` and 1 more)")
    assert fs[4]["metrics"]["scopes_not_checked"] == [
        "the CTE `c5`", "the CTE `c6`", "the CTE `c7`", "the CTE `c8`"]


def test_nested_labels_in_the_more_line_are_innermost_only():
    from truequery import resultcheck as RC
    out: list = []
    rest = ["the derived table `t1` in the derived table `t2` in the CTE `c`",
            "the second UNION branch in the derived table `u`"]
    RC._too_many(rest, "t", "c", out)
    assert out[0].why == ("2 more scopes not checked: limit of 4 (the derived "
                          "table `t1`, the second UNION branch)")


def test_sixty_nested_derived_tables_keep_the_line_short():
    from truequery import resultcheck as RC
    sql = PER_USER
    for k in range(1, 60):
        sql = (f"SELECT t{k}.user_id, SUM(t{k}.rev) AS rev FROM ({sql}) t{k} "
               f"JOIN users u{k} ON u{k}.id = t{k}.user_id GROUP BY t{k}.user_id")
    shape = RC.parse_shape(sql, "duckdb")
    deferred: list = []
    RC.check_fanout(shape, type("R", (), {"dialect": "duckdb"})(), {}, "t",
                    "c", deferred=deferred)
    more: list = []
    RC._too_many(deferred[-1], "t", "c", more)
    assert more[0].why.startswith("56 more scopes not checked: limit of 4 "
                                  "(the derived table `t56`, the derived "
                                  "table `t55`, the derived table `t54` and "
                                  "53 more)"), more[0].why
    assert len(more[0].why) < 200


# F2: GROUP BY ALL groups by the SELECT list's other columns.
GROUP_ALL = ("SELECT s.k, SUM(i.mem) AS m FROM inst i JOIN settings s "
             "ON s.inst_uuid = i.uuid GROUP BY ALL")


def test_group_by_all_is_per_group_not_one_group(monkeypatch, shop):
    (f,) = fanout(GROUP_ALL, monkeypatch, shop, "duck")
    assert f["status"] == "pass", f


def test_group_by_all_inside_a_cte(monkeypatch, shop):
    sql = f"WITH g AS ({GROUP_ALL}) SELECT * FROM g"
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "pass" and f["metrics"]["scope"] == "the CTE `g`", f


def test_group_by_all_still_finds_a_repeat(monkeypatch, shop):
    sql = ("SELECT m.status, SUM(i.mem) AS t FROM machines m JOIN inst i "
           "ON i.uuid = m.inst_uuid JOIN settings s ON s.inst_uuid = i.uuid "
           "GROUP BY ALL")
    (f,) = fanout(sql, monkeypatch, shop, "duck")
    assert f["status"] == "fail" and f["metrics"]["joined_rows"] == 7, f


@pytest.mark.parametrize("sql,dialect", [
    ("SELECT s.k, SUM(i.mem) AS m, ROW_NUMBER() OVER () AS r FROM inst i "
     "JOIN settings s ON s.inst_uuid = i.uuid GROUP BY ALL", "duckdb"),
    ("SELECT s.k, SUM(i.mem) FROM inst i JOIN settings s "
     "ON s.inst_uuid = i.uuid GROUP BY ROLLUP (s.k)", "postgres"),
    ("SELECT s.k, SUM(i.mem) FROM inst i JOIN settings s "
     "ON s.inst_uuid = i.uuid GROUP BY CUBE (s.k)", "postgres"),
    ("SELECT s.k, SUM(i.mem) FROM inst i JOIN settings s "
     "ON s.inst_uuid = i.uuid GROUP BY GROUPING SETS ((s.k), ())", "postgres"),
])
def test_groupings_not_read_are_not_checked(sql, dialect):
    from truequery import resultcheck as RC
    shape = RC.parse_shape(sql, dialect)
    groups, problem = RC._group_exprs(shape.select)
    assert groups is None and problem, problem


def test_group_by_all_counting_query():
    from truequery import resultcheck as RC
    shape = RC.parse_shape(GROUP_ALL, "duckdb")
    groups, problem = RC._group_exprs(shape.select)
    assert problem is None and [g.sql() for g in groups] == ["s.k"]


# F3: LATERAL and APPLY are named as not checked.
LATERAL_WHY = ("it is a LATERAL subquery, which reads the outer query's rows, "
               "so it can't run on its own")


@pytest.mark.parametrize("sql,dialect,label", [
    ("SELECT u.name, d.rev FROM users u JOIN LATERAL (SELECT SUM(o.amount) "
     "AS rev FROM orders o JOIN order_items i ON i.order_id = o.id "
     "WHERE o.user_id = u.id) d ON TRUE", "duckdb", "the LATERAL subquery `d`"),
    ("SELECT u.name, d.rev FROM users u, LATERAL (SELECT SUM(o.amount) AS rev "
     "FROM orders o JOIN order_items i ON i.order_id = o.id "
     "WHERE o.user_id = u.id) d", "postgres", "the LATERAL subquery `d`"),
    ("SELECT u.name, d.rev FROM users u CROSS APPLY (SELECT SUM(o.amount) AS "
     "rev FROM orders o JOIN order_items i ON i.order_id = o.id "
     "WHERE o.user_id = u.id) d", "tsql", "the LATERAL subquery `d`"),
])
def test_lateral_is_named_as_not_checked(sql, dialect, label):
    assert _reach(sql, dialect) == [(label, LATERAL_WHY)]


# Nits.
def test_name_of_a_cte_elsewhere_gives_the_right_reason(monkeypatch, shop,
                                                        conn):
    sql = ("SELECT * FROM (WITH order_items AS (SELECT 1 AS order_id, 5 AS qty) "
           "SELECT order_id, qty FROM order_items) a JOIN (" + PER_USER
           + ") b ON 1 = 1")
    fs = fanout(sql, monkeypatch, shop, conn)
    whys = [f["why"] for f in fs if f["metrics"].get("scope")
            == "the derived table `b`"]
    assert whys == ["order_items is also the name of a CTE elsewhere in the "
                    "query, so it can't run on its own (in the derived table "
                    "`b`)"], fs


def test_main_query_lines_carry_their_scope(monkeypatch, shop, conn):
    sql = ("SELECT o.user_id, SUM(o.amount) AS s FROM orders o "
           "JOIN order_items i ON i.order_id = o.id GROUP BY o.user_id")
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["metrics"]["scope"] == "the main query"
    assert "in the main query" not in f["why"]


def test_select_alias_in_partition_by_is_not_checked(monkeypatch, shop):
    sql = ("SELECT o.user_id AS uid, SUM(o.amount) OVER (PARTITION BY uid) "
           "AS s FROM orders o JOIN order_items i ON i.order_id = o.id")
    fs = fanout(sql, monkeypatch, shop, "duck")
    assert [f["status"] for f in fs] == ["not_applicable"], fs
    assert fs[0]["why"] == ("its window partitions by uid, a name from its own "
                            "SELECT list, which the counting query can't read, "
                            "so that window aggregate isn't measured")


# -- fix round 4 ---------------------------------------------------------------------
PU = ("pu AS (SELECT u.id, SUM(o.amount) AS s FROM users u JOIN orders o "
      "ON o.user_id = u.id JOIN order_items i ON i.order_id = o.id "
      "GROUP BY u.id)")


# B3: a join to a filtered side keeps only some of the scope's groups.
@pytest.mark.parametrize("sql", [
    # N4, N5: a filtered CTE joined on the group
    f"WITH {PU}, vip AS (SELECT id FROM users WHERE name = 'Cy') "
    "SELECT pu.s FROM pu JOIN vip ON vip.id = pu.id",
    f"WITH {PU}, vip AS (SELECT id FROM users WHERE name = 'Cy') "
    "SELECT pu.s FROM pu JOIN vip USING (id)",
    # N1, N2: a filtered derived table, either order
    f"WITH {PU} SELECT pu.s FROM pu JOIN (SELECT id FROM users WHERE id = 3) v "
    "ON v.id = pu.id",
    f"WITH {PU} SELECT pu.s FROM (SELECT id FROM users WHERE name = 'Cy') v "
    "JOIN pu ON pu.id = v.id",
    # N3, N12, N20: a literal or IN in a join's ON
    f"WITH {PU} SELECT pu.s FROM pu JOIN users u ON u.id = pu.id "
    "AND u.name = 'Cy'",
    f"WITH {PU} SELECT pu.s FROM pu JOIN users u ON u.id = pu.id "
    "AND u.id IN (3)",
    f"WITH {PU} SELECT pu.s FROM users st JOIN pu ON pu.id = 3",
    # N17: a CTE whose WHERE picks groups
    f"WITH {PU}, c AS (SELECT user_id FROM orders WHERE status = 'void' "
    "GROUP BY user_id) SELECT pu.s FROM c JOIN pu ON pu.id = c.user_id",
    # N18: LEFT JOIN with the scope on the right of a one-literal source
    f"WITH {PU} SELECT pu.s FROM (SELECT 3 AS id) k LEFT JOIN pu "
    "ON pu.id = k.id",
    # N19: NATURAL
    f"WITH {PU}, vip AS (SELECT 3 AS id) SELECT s FROM pu NATURAL JOIN vip",
    # another join filters the FROM source's partner
    f"WITH {PU}, vip AS (SELECT id FROM users WHERE name = 'Cy') "
    "SELECT pu.s FROM pu JOIN users u ON u.id = pu.id JOIN vip "
    "ON vip.id = u.id",
    # a VALUES source, and a one-row total on the other side
    f"WITH {PU} SELECT pu.s FROM (VALUES (3)) AS k(id) JOIN pu ON pu.id = k.id",
    f"WITH {PU}, t AS (SELECT MAX(id) AS id FROM users) "
    "SELECT pu.s FROM pu JOIN t ON t.id = pu.id",
    # an EXISTS in the ON
    f"WITH {PU} SELECT pu.s FROM pu JOIN users u ON u.id = pu.id AND EXISTS "
    "(SELECT 1 FROM orders o WHERE o.user_id = u.id)",
    # a filtered side reached through a chain of CTEs
    f"WITH {PU}, v0 AS (SELECT id FROM users WHERE id < 3), v1 AS "
    "(SELECT id FROM v0) SELECT pu.s FROM pu JOIN v1 ON v1.id = pu.id",
])
def test_join_to_a_filtered_side_narrows_the_scope(sql):
    assert _reach(sql) == [("the CTE `pu`", NARROWED)], sql


@pytest.mark.parametrize("sql", [
    # the preserved side of a LEFT JOIN, whatever the other side holds
    f"WITH {PU}, vip AS (SELECT id FROM users WHERE name = 'Cy') "
    "SELECT pu.id, pu.s, vip.id AS v FROM pu LEFT JOIN vip ON vip.id = pu.id",
    # unfiltered other sides: a table, a grouped CTE, a CTE over a table
    f"WITH {PU} SELECT u.name, pu.s FROM users u JOIN pu ON pu.id = u.id",
    f"WITH {PU}, n AS (SELECT o.user_id, COUNT(*) AS c FROM orders o "
    "GROUP BY o.user_id) SELECT pu.s, n.c FROM pu JOIN n ON n.user_id = pu.id",
    f"WITH {PU}, uu AS (SELECT id, name FROM users) "
    "SELECT uu.name, pu.s FROM uu JOIN pu ON pu.id = uu.id",
    # a later LEFT JOIN of a filtered side doesn't drop the scope's rows
    f"WITH {PU}, vip AS (SELECT id FROM users WHERE name = 'Cy') "
    "SELECT u.name, pu.s FROM users u JOIN pu ON pu.id = u.id "
    "LEFT JOIN vip ON vip.id = u.id",
])
def test_join_to_an_unfiltered_side_keeps_the_scope(sql):
    assert _reach(sql) == [("the CTE `pu`", None)], sql


def test_filtered_join_is_not_a_finding_live(monkeypatch, shop, conn):
    sql = (f"WITH {PU}, vip AS (SELECT id FROM users WHERE name = 'Cy') "
           "SELECT pu.s FROM pu JOIN vip ON vip.id = pu.id")
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "not_applicable", f
    assert f["why"] == f"{NARROWED} (in the CTE `pu`)"
    assert code == 0


# F4: a condition or an ordering on the total itself keeps it measured.
@pytest.mark.parametrize("sql,why", [
    (f"WITH {PU} SELECT id, s FROM pu ORDER BY s DESC LIMIT 1", None),
    (f"WITH {PU} SELECT id, s FROM pu WHERE s > 100", None),
    (f"WITH {PU} SELECT id, s FROM pu WHERE pu.s > 100 AND pu.s < 900", None),
    (f"WITH {PU} SELECT p.id, SUM(p.s) AS t FROM pu p GROUP BY p.id "
     "HAVING SUM(p.s) > 10", None),
    (f"WITH {PU} SELECT id, s FROM pu QUALIFY ROW_NUMBER() OVER "
     "(ORDER BY s DESC) = 1", None),
    (f"WITH {PU} SELECT id, s AS total FROM pu ORDER BY total DESC LIMIT 1",
     None),
    # mixed with another column, or ordered by something else
    (f"WITH {PU} SELECT id, s FROM pu WHERE s > 100 AND id = 3", NARROWED),
    (f"WITH {PU} SELECT id, s FROM pu ORDER BY id LIMIT 1", NARROWED),
    (f"WITH {PU} SELECT id, s FROM pu ORDER BY s, id LIMIT 1", NARROWED),
    (f"WITH {PU} SELECT id, s FROM pu WHERE s > (SELECT AVG(o.amount) "
     "FROM orders o)", NARROWED),
    # an alias of the total that a column of the FROM item shadows: the
    # WHERE reads the column (fix round 5, F7)
    (f"WITH {PU} SELECT pu.s AS id FROM pu WHERE id = 3", NARROWED),
    (f"WITH {PU} SELECT p.s AS id FROM pu AS p(id, s) WHERE id = 3", NARROWED),
    (f"WITH {PU} SELECT d.s AS id FROM (SELECT * FROM pu) d WHERE id = 3",
     NARROWED),
    (f"WITH {PU} SELECT pu.s AS total FROM pu WHERE total > 100", None),
    (f"WITH {PU} SELECT pu.s AS id FROM pu ORDER BY id DESC LIMIT 1", None),
    # a scalar subquery over the total: not followed (a follow-up)
    (f"WITH {PU} SELECT (SELECT MAX(s) FROM pu) AS m", RC_UNFOLLOWED),
])
def test_condition_on_the_total_keeps_it_measured(sql, why):
    assert _reach(sql) == [("the CTE `pu`", why)], sql


def test_top_customer_by_revenue_fires_live(monkeypatch, shop, conn):
    sql = f"WITH {PU} SELECT id, s FROM pu ORDER BY s DESC LIMIT 1"
    (f,) = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and f["metrics"]["scope"] == "the CTE `pu`"


def test_shadowed_alias_filter_is_not_checked_live(monkeypatch, shop, conn):
    sql = f"WITH {PU} SELECT pu.s AS id FROM pu WHERE id = 3"
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "not_applicable", f
    assert f["why"] == f"{NARROWED} (in the CTE `pu`)"
    assert code == 0
