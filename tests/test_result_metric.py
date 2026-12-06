"""`result/metric-reconciles` (`verify --query … --metric <name>`): it
matches, it differs, every not-applicable reason, a grouped query against
a grouped metric, on SQLite, DuckDB and Postgres (TRUEQUERY_TEST_PG_DSN)."""

from __future__ import annotations

import json

import pytest

import pg_shop
from resultcheck_shop import S, by_rule, make_shop, run_cli

ORDERS = (
    "version: 2\ndataset: orders\ntable: orders\nkeys: [id]\n"
    "grain: one row per order\ncolumns:\n  id: {type: integer}\n"
    "  user_id: {type: integer}\n  amount: {type: integer}\n"
    "  status: {type: string}\n  created_at: {type: string}\n")
METRICS = {
    "revenue": ("metric: revenue\nkind: simple\ndataset: orders\n"
                "measure: {agg: sum, column: amount, where: \"status = 'paid'\"}\n"),
    "revenue_by_user": ("metric: revenue_by_user\nkind: simple\ndataset: orders\n"
                        "grain: [user_id]\nmeasure: {agg: sum, column: amount, "
                        "where: \"status = 'paid'\"}\n"),
    "paid_share": ("metric: paid_share\nkind: ratio\ndataset: orders\n"
                   "numerator: {agg: count, column: id, where: \"status = 'paid'\"}\n"
                   "denominator: {agg: count, column: id}\n"),
}
PAID = sum(o[2] for o in S.ORDERS if o[3] == "paid")
FANOUT = ("SELECT SUM(o.amount) AS revenue FROM orders o JOIN order_items i "
          "ON i.order_id = o.id WHERE o.status = 'paid'")


def add_metrics(root):
    (root / "contracts").mkdir(exist_ok=True)
    (root / "contracts" / "orders.yaml").write_text(ORDERS, encoding="utf-8")
    (root / "metrics").mkdir(exist_ok=True)
    for name, text in METRICS.items():
        (root / "metrics" / f"{name}.yaml").write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def shop(tmp_path):
    return add_metrics(make_shop(tmp_path))


def metric_check(root, monkeypatch, sql, metric, *extra):
    code, out, err = run_cli(["verify", "--sql", sql, "--metric", metric, *extra,
                              "--json"], monkeypatch, root)
    doc = json.loads(out) if out.strip() else None
    found = by_rule(doc, "result/metric-reconciles") if doc else []
    return code, (found[0] if found else None), err


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_matches(shop, monkeypatch, conn):
    for sql in ("SELECT SUM(amount) AS revenue FROM orders WHERE status = 'paid'",
                "SELECT SUM(amount) AS revenue FROM orders WHERE status IN ('paid')",
                "SELECT SUM(o.amount) AS revenue FROM orders o WHERE o.status = 'paid' "
                "AND o.user_id IN (1, 2) AND o.id BETWEEN 100 AND 200",
                "SELECT SUM(amount) AS total FROM orders WHERE status = 'paid' "
                "AND id >= 102"):
        code, f, err = metric_check(shop, monkeypatch, sql, "revenue",
                                    "--connection", conn)
        assert f["status"] == "pass", (sql, f, err)
        assert f["why"] == "revenue matches metrics/"
        assert f["metrics"]["groups_differ"] == 0
        assert code == 0


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_differs(shop, monkeypatch, conn):
    code, f, _ = metric_check(shop, monkeypatch, FANOUT, "revenue",
                              "--connection", conn)
    assert code == 1 and f["status"] == "fail" and f["severity"] == "warning"
    assert f["why"] == (f"the query gives {2 * 23800 - 1800:,}, but revenue as "
                        f"metrics/ defines it gives {PAID:,} for the same slice")
    assert f["metrics"]["max_rel_diff"] == pytest.approx(1 - PAID / 45800)
    # a wrong filter, no join
    code, f, _ = metric_check(shop, monkeypatch,
                              "SELECT SUM(amount) AS revenue FROM orders WHERE "
                              "status IN ('paid', 'lost')", "revenue",
                              "--connection", conn)
    assert code == 1 and f["status"] == "fail"
    # a ratio
    code, f, _ = metric_check(shop, monkeypatch,
                              "SELECT CAST(SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 "
                              "END) AS FLOAT) / COUNT(*) AS paid_share FROM orders",
                              "paid_share", "--connection", conn)
    assert f["status"] == "pass", f
    code, f, _ = metric_check(shop, monkeypatch,
                              "SELECT CAST(SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 "
                              "END) AS FLOAT) / 5 AS paid_share FROM orders",
                              "paid_share", "--connection", conn)
    assert f["status"] == "fail"


def test_the_evidence_keeps_no_value(shop, monkeypatch):
    run_cli(["verify", "--sql", FANOUT, "--metric", "revenue"], monkeypatch, shop)
    ev = (shop / ".truequery" / "evidence.jsonl").read_text(encoding="utf-8")
    assert "metric-reconciles" in ev
    assert "45800" not in ev and "23800" not in ev and "45,800" not in ev


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_grouped_query_against_grouped_metric(shop, monkeypatch, conn):
    ok = ("SELECT user_id, SUM(amount) AS revenue_by_user FROM orders "
          "WHERE status = 'paid' GROUP BY user_id")
    code, f, _ = metric_check(shop, monkeypatch, ok, "revenue_by_user",
                              "--connection", conn)
    assert code == 0 and f["status"] == "pass"
    assert f["why"] == "revenue_by_user matches metrics/ in all 3 groups (user_id)"
    by_position = ok.replace("GROUP BY user_id", "GROUP BY 1")
    _, f, _ = metric_check(shop, monkeypatch, by_position, "revenue_by_user",
                           "--connection", conn)
    assert f["status"] == "pass"
    wrong = ("SELECT user_id, SUM(amount) AS revenue_by_user FROM orders "
             "WHERE status IN ('paid', 'lost') GROUP BY user_id")
    code, f, _ = metric_check(shop, monkeypatch, wrong, "revenue_by_user",
                              "--connection", conn)
    assert code == 1 and f["status"] == "fail"
    assert f["why"].startswith("1 of 3 groups (user_id) differ")
    assert f["metrics"]["groups_differ"] == 1
    # a group on one side only (user 3 has only a failed order)
    every = ("SELECT user_id, SUM(amount) AS revenue_by_user FROM orders "
             "GROUP BY user_id")
    _, f, _ = metric_check(shop, monkeypatch, every, "revenue_by_user",
                           "--connection", conn)
    assert f["status"] == "fail" and f["metrics"]["only_in_query"] == 0


NOT_APPLICABLE = [
    ("SELECT SUM(amount) AS revenue FROM orders WHERE status = 'paid' UNION ALL "
     "SELECT 1", "revenue", "it isn't a plain SELECT"),
    ("WITH p AS (SELECT * FROM orders) SELECT SUM(amount) AS revenue FROM p",
     "revenue", "it has a CTE"),
    ("SELECT SUM(amount) AS revenue FROM orders HAVING SUM(amount) > 0",
     "revenue", "it has a HAVING"),
    ("SELECT SUM(amount) AS revenue FROM orders LIMIT 1", "revenue", "it has a LIMIT"),
    ("SELECT DISTINCT SUM(amount) AS revenue FROM orders", "revenue",
     "it is SELECT DISTINCT"),
    ("SELECT SUM(amount) OVER () AS revenue FROM orders", "revenue",
     "it uses window functions"),
    ("SELECT SUM(qty) AS revenue FROM order_items", "revenue",
     "it doesn't read orders (the metric's dataset) once, as a table"),
    ("SELECT SUM(a.amount) AS revenue FROM orders a JOIN orders b ON a.id = b.id",
     "revenue", "it reads orders more than once"),
    ("SELECT status, SUM(amount) AS revenue FROM orders GROUP BY status",
     "revenue", "its GROUP BY (status) isn't the metric's grain (none (a total))"),
    ("SELECT SUM(amount) AS revenue_by_user FROM orders", "revenue_by_user",
     "its GROUP BY (none (a total)) isn't the metric's grain (user_id)"),
    ("SELECT UPPER(status), SUM(amount) AS revenue FROM orders GROUP BY UPPER(status)",
     "revenue", "its GROUP BY has UPPER(status), which isn't a column of the "
     "metric's dataset"),
    ("SELECT SUM(amount) AS revenue FROM orders WHERE status LIKE 'p%'", "revenue",
     "its WHERE has LIKE; only an AND of =, IN, <, <=, >, >= and BETWEEN on the "
     "dataset's columns compares"),
    ("SELECT SUM(amount) AS revenue FROM orders WHERE status = 'paid' OR id = 1",
     "revenue", "its WHERE has OR;"),
    ("SELECT SUM(amount) AS revenue FROM orders WHERE LOWER(status) = 'paid'",
     "revenue", "its WHERE has LOWER;"),
    ("SELECT SUM(amount) AS revenue FROM orders WHERE status <> 'paid'",
     "revenue", "its WHERE has NEQ;"),
    ("SELECT SUM(amount) AS revenue FROM orders WHERE id IN (SELECT order_id FROM "
     "order_items)", "revenue", "its WHERE has SUBQUERY;"),
    ("SELECT SUM(amount) AS revenue FROM orders WHERE user_id = id", "revenue",
     "its WHERE compares a column with another column; only literals compare"),
    ("SELECT SUM(amount) AS revenue FROM orders WHERE discount_code = 'x'",
     "revenue", "its WHERE tests discount_code, which isn't a column of the metric's contract"),
    ("SELECT SUM(o.amount) AS revenue FROM orders o JOIN users u ON u.id = o.user_id "
     "WHERE status = 'paid'", "revenue", "its WHERE tests status, which isn't a "
     "column of the metric's contract (qualify it with the table's alias)"),
    ("SELECT SUM(o.amount) AS revenue FROM orders o JOIN users u ON u.id = o.user_id "
     "WHERE u.country = 'DE'", "revenue", "its WHERE tests u.country"),
    ("SELECT SUM(amount) AS a, COUNT(*) AS b FROM orders", "revenue",
     "no result column is named revenue"),
    ("SELECT SUM(amount) AS revenue_by_user FROM orders GROUP BY user_id",
     "revenue_by_user", "the grain column user_id isn't in the SELECT list"),
]


@pytest.mark.parametrize("sql,metric,why", NOT_APPLICABLE)
def test_not_applicable_reasons(shop, monkeypatch, sql, metric, why):
    code, f, err = metric_check(shop, monkeypatch, sql, metric)
    assert f is not None, err
    assert f["status"] == "not_applicable", f
    assert f["why"].startswith(why), f["why"]


def test_no_contract_is_not_applicable():
    from truequery import resultmetric
    plan, why = resultmetric.applicability(
        "SELECT COUNT(page) AS clicks FROM raw_clicks", "duckdb",
        {"metric": "clicks", "dataset": "raw_clicks"}, None)
    assert plan is None
    assert why == "no contract for the metric's dataset raw_clicks, so its columns aren't known"


def test_truncated_result_is_not_verified(tmp_path, monkeypatch):
    root = add_metrics(make_shop(tmp_path, extra="verify_query: {max_rows: 2}\n"))
    _, f, _ = metric_check(root, monkeypatch,
                           "SELECT user_id, SUM(amount) AS revenue_by_user FROM "
                           "orders WHERE status = 'paid' GROUP BY user_id",
                           "revenue_by_user")
    assert f["status"] == "not_verified" and "max_rows" in f["why"]


def test_unknown_metric_and_receipt(shop, monkeypatch):
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x", "--metric", "nope"],
                             monkeypatch, shop)
    assert code == 2 and "no metric named nope in metrics/" in err
    code, out, _ = run_cli(["verify", "--sql", FANOUT, "--metric", "revenue"],
                           monkeypatch, shop)
    assert ("ad-hoc [result/metric-reconciles] the query gives 45,800, but revenue "
            "as metrics/ defines it gives 23,800 for the same slice") in out
    # without --metric, a column named after the metric is still compared
    code, out, _ = run_cli(["verify", "--sql", FANOUT], monkeypatch, shop)
    assert "[result/metric-reconciles] the query gives 45,800" in out
    assert "(metric:revenue, linked: an output column has its name)" in out
    # no column has a metric's name: the check isn't listed at all
    code, out, _ = run_cli(["verify", "--sql", FANOUT.replace("AS revenue",
                                                              "AS total")],
                           monkeypatch, shop)
    assert "metric-reconciles" not in out


def test_allow_result_takes_the_metric_rule(shop, monkeypatch):
    code, out, _ = run_cli(["verify", "--sql", FANOUT, "--metric", "revenue",
                            "--allow-result", "result/metric-reconciles",
                            "--allow-result", "result/join-fanout"],
                           monkeypatch, shop)
    # The metric is a declaration: --allow-result can't silence it (only
    # the owner's exception in the metric's file can); the fan-out, our
    # own guess, is still ignored.
    assert code == 1
    assert "Ignored      result/join-fanout on ad-hoc (ignored: --allow-result" in out
    assert ("Not ignored  result/metric-reconciles on ad-hoc (metric:revenue): "
            "--allow-result doesn't cover a finding from a declaration; only "
            "the owner can waive it, with an exception in "
            "metrics/revenue.yaml") in out
    assert "Ignored      result/metric-reconciles" not in out


# -- Postgres -------------------------------------------------------------------
ENV = "TQ_METRIC_DSN"


@pytest.fixture(scope="module")
def pg():
    s = pg_shop.Shop()
    s.run_admin([f'ALTER DATABASE "{s.db}" SET search_path = shop'])
    yield s
    s.drop()


def test_postgres(tmp_path, monkeypatch, pg):
    monkeypatch.setenv(ENV, pg.dsn("ro"))
    root = tmp_path / "pg"
    root.mkdir()
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        f"  shop_pg: {{kind: postgres, dsn_env: {ENV}}}\n"
        "default_connection: shop_pg\n```\n", encoding="utf-8")
    add_metrics(root)
    code, f, err = metric_check(root, monkeypatch, FANOUT, "revenue")
    assert code == 1 and f["status"] == "fail", err
    assert "gives 45,800" in f["why"] and "gives 23,800" in f["why"]
    _, f, _ = metric_check(root, monkeypatch,
                           "SELECT SUM(amount) AS revenue FROM shop.orders WHERE "
                           "status = 'paid'", "revenue")
    assert f["status"] == "pass"
    _, f, _ = metric_check(root, monkeypatch,
                           "SELECT user_id, SUM(amount) AS revenue_by_user FROM orders "
                           "WHERE status = 'paid' GROUP BY user_id", "revenue_by_user")
    assert f["status"] == "pass", f
    _, f, _ = metric_check(root, monkeypatch,
                           "SELECT SUM(amount) AS revenue FROM orders WHERE "
                           "status ILIKE 'p%'", "revenue")
    assert f["status"] == "not_applicable"
