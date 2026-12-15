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
