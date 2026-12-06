"""The grain and metric checks run without flags when the project declares
them: a `.sql` file named after a confirmed contract's dataset is held to
its key, and an output column named after a metric is compared with it.
Flags still win; nothing is guessed when it isn't declared."""

from __future__ import annotations

import pytest

from resultcheck_shop import by_rule, make_shop, run_cli
from test_result_metric import METRICS, add_metrics
from truequery import hookquery as HQ
from truequery import project as P
from truequery import resultcheck as RC

pytest.importorskip("duckdb")

FANNED = ("SELECT o.id, o.amount, i.sku FROM orders o "
          "JOIN order_items i ON i.order_id = o.id")
PER_ORDER = "SELECT o.id, o.amount FROM orders o WHERE o.status = 'paid'"
PER_USER = "SELECT user_id, SUM(amount) AS total FROM orders GROUP BY user_id"
WIDE = ("version: 2\ndataset: orders_wide\ntable: orders_wide\nkeys: [id]\n"
        "grain: one row per order\ncolumns:\n  id: {type: integer}\n")


@pytest.fixture
def shop(tmp_path):
    root = add_metrics(make_shop(tmp_path / "p"))
    (root / "contracts" / "orders_wide.yaml").write_text(WIDE, encoding="utf-8")
    (root / "models").mkdir()
    return root


def verify_file(root, monkeypatch, name, sql, *extra):
    (root / "models" / name).write_text(sql + "\n", encoding="utf-8")
    import json
    code, out, err = run_cli(["verify", "--query", f"models/{name}", "--json",
                              *extra], monkeypatch, root)
    return json.loads(out)


# -- grain -------------------------------------------------------------------------
def test_file_named_after_a_dataset_is_held_to_its_key(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", FANNED)
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "fail"
    assert grain["why"].startswith("grain (id) isn't unique")
    assert grain["why"].endswith("(grain from the orders_wide contract, "
                                 "contract:orders_wide:key: the file is named "
                                 "after it)")
    (fan,) = by_rule(doc, RC.FANOUT)
    assert "done here from the orders_wide contract" in fan["why"]


def test_file_named_after_a_dataset_that_keeps_its_grain(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", PER_ORDER)
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "pass"


def test_key_not_in_the_result_is_not_applicable(shop, monkeypatch):
    """A file named orders.sql that doesn't return orders' key may not
    build the dataset: nothing is claimed."""
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", PER_USER)
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "not_applicable"
    assert grain["why"] == ("the result doesn't return the key of the "
                            "orders_wide contract this file is named after "
                            "(id), so its grain wasn't checked; if this file "
                            "does not build orders_wide, ask the user (the "
                            "data's owner) to declare the files that do with "
                            "`built_by:` in "
                            "contracts/orders_wide.yaml")


@pytest.mark.parametrize("name", ["answer.sql", "orders_report.sql"])
def test_other_file_names_get_no_grain(shop, monkeypatch, name):
    doc = verify_file(shop, monkeypatch, name, FANNED)
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "not_applicable"
    assert grain["why"].startswith("no grain was given")


def test_a_file_reading_its_namesake_gets_no_grain(shop, monkeypatch):
    """orders.sql that reads the orders table queries it; it doesn't build
    it (one row per item is fine there)."""
    doc = verify_file(shop, monkeypatch, "orders.sql", FANNED)
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "not_applicable"


def test_assertion_files_get_no_grain(shop, monkeypatch):
    (shop / "tests").mkdir()
    (shop / "tests" / "orders_wide.sql").write_text(FANNED + "\n",
                                                    encoding="utf-8")
    import json
    _, out, _ = run_cli(["verify", "--query", "tests/orders_wide.sql",
                         "--json"], monkeypatch, shop)
    (grain,) = by_rule(json.loads(out), RC.GRAIN)
    assert grain["status"] == "not_applicable"


def test_two_metric_named_columns_are_both_compared(shop, monkeypatch):
    """Adding a second metric-named column never hides the first."""
    doc = verify_file(shop, monkeypatch, "q.sql",
                      "SELECT SUM(amount) AS revenue, COUNT(*) AS paid_share "
                      "FROM orders")
    assert sorted(m["metrics"]["metric"] for m in by_rule(doc, RC.METRIC)) \
        == ["paid_share", "revenue"]


def test_dataset_flag_with_no_keys_adds_nothing(shop, monkeypatch):
    (shop / "contracts" / "users.yaml").write_text(
        "version: 2\ndataset: users\ntable: users\nkeys: []\n"
        "grain: one row per user\n", encoding="utf-8")
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", FANNED,
                      "--dataset", "users")
    # users gives no key; the file's own declared grain still runs.
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "fail"
    assert grain["metrics"]["declaration"] == "contract:orders_wide:key"


def test_draft_contract_gives_no_grain(shop, monkeypatch):
    (shop / "contracts" / "orders_wide.yaml").write_text(
        WIDE + "status: draft\n", encoding="utf-8")
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", FANNED)
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "not_applicable"


def test_grain_flag_adds_a_check(shop, monkeypatch):
    """--grain adds its own check; the declared grain still runs."""
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", FANNED,
                      "--grain", "id,sku")
    declared, flag = by_rule(doc, RC.GRAIN)
    assert declared["status"] == "fail"
    assert declared["metrics"]["declaration"] == "contract:orders_wide:key"
    assert flag["status"] == "pass" and "contract" not in flag["why"]
    assert "declaration" not in flag["metrics"]


def test_inline_sql_gets_no_grain(shop, monkeypatch):
    import json
    _, out, _ = run_cli(["verify", "--sql", FANNED, "--json"], monkeypatch, shop)
    (grain,) = by_rule(json.loads(out), RC.GRAIN)
    assert grain["status"] == "not_applicable"


# -- metric --------------------------------------------------------------------------
def test_metric_named_column_is_compared(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "rev.sql",
                      "SELECT SUM(amount) AS revenue FROM orders")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "fail"  # the metric counts paid orders only
    assert m["why"].endswith("(metric:revenue, linked: an output column has "
                             "its name)")


def test_metric_matching_is_a_pass(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "rev.sql",
                      "SELECT SUM(amount) AS revenue FROM orders "
                      "WHERE status = 'paid'")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "pass"


@pytest.mark.parametrize("sql", [
    "SELECT SUM(amount) AS total FROM orders",                 # no metric's name
    "SELECT COUNT(*) AS revenue FROM users",                   # not its dataset
])
def test_no_metric_without_a_clear_match(shop, monkeypatch, sql):
    doc = verify_file(shop, monkeypatch, "q.sql", sql)
    assert by_rule(doc, RC.METRIC) == []


def test_row_level_column_named_after_a_metric_is_not_compared(shop,
                                                                monkeypatch):
    """A column with a metric's name in a row-level query isn't a total."""
    (shop / "metrics" / "amount.yaml").write_text(
        "metric: amount\nkind: simple\ndataset: orders\n"
        "measure: {agg: sum, column: amount}\n", encoding="utf-8")
    doc = verify_file(shop, monkeypatch, "rows.sql",
                      "SELECT id, amount FROM orders WHERE status = 'paid'")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "not_applicable"
    assert m["why"].startswith("the result column amount isn't an aggregate")


def test_a_slice_the_metric_never_counts(shop, monkeypatch):
    """Linked by name only, it's exploration: nothing to compare. Asked for
    with --metric, it's a finding that says why."""
    sql = "SELECT SUM(amount) AS revenue FROM orders WHERE status = 'failed'"
    (m,) = by_rule(verify_file(shop, monkeypatch, "rev.sql", sql), RC.METRIC)
    assert m["status"] == "not_applicable"
    assert m["why"].startswith("revenue counts no row in this slice")
    (m,) = by_rule(verify_file(shop, monkeypatch, "rev.sql", sql,
                               "--metric", "revenue"), RC.METRIC)
    assert m["status"] == "fail"
    assert "gives nothing (no row in this slice is one it counts)" in m["why"]


@pytest.mark.parametrize("sql", [
    # a correct zero: the metric's total over no rows is NULL
    "SELECT COALESCE(SUM(amount), 0) AS revenue FROM orders "
    "WHERE status = 'paid' AND user_id = 99",
    "SELECT IFNULL(SUM(amount), 0) AS revenue FROM orders "
    "WHERE status = 'paid' AND user_id = 99",
    # a group with no paid orders: 0 against a group the metric doesn't have
    "SELECT user_id, SUM(CASE WHEN status = 'paid' THEN amount ELSE 0 END) "
    "AS revenue_by_user FROM orders GROUP BY user_id",
])
def test_correct_queries_are_not_flagged(shop, monkeypatch, sql):
    doc = verify_file(shop, monkeypatch, "q.sql", sql)
    assert [m["status"] for m in by_rule(doc, RC.METRIC)
            if m["status"] == "fail"] == []


def test_round_is_compared_at_its_places(shop, monkeypatch):
    (shop / "metrics" / "avg_amount.yaml").write_text(
        "metric: avg_amount\nkind: simple\ndataset: orders\n"
        "measure: {agg: avg, column: amount}\n", encoding="utf-8")
    # AVG(amount) is 4,266.5; rounded to 0 places it's 4,267 (or 4,266)
    doc = verify_file(shop, monkeypatch, "q.sql",
                      "SELECT ROUND(AVG(amount)) AS avg_amount FROM orders")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "pass"
    doc = verify_file(shop, monkeypatch, "q.sql",
                      "SELECT ROUND(AVG(amount) + 2) AS avg_amount FROM orders")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "not_applicable"  # arithmetic: not compared
    doc = verify_file(shop, monkeypatch, "q.sql",
                      "SELECT ROUND(AVG(amount) + 2) AS avg_amount FROM orders",
                      "--metric", "avg_amount")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "fail"  # 4,269 is off by more than half a unit


@pytest.mark.parametrize("sql", [
    "SELECT CAST(SUM(amount) AS INTEGER) AS revenue FROM orders "
    "WHERE status = 'paid'",
    "SELECT SUM(amount) / 100.0 AS revenue FROM orders WHERE status = 'paid'",
])
def test_wrapped_aggregates_are_not_compared_without_the_flag(shop,
                                                              monkeypatch, sql):
    (m,) = by_rule(verify_file(shop, monkeypatch, "q.sql", sql), RC.METRIC)
    assert m["status"] == "not_applicable"
    assert "isn't compared without --metric" in m["why"]


def test_round_of_the_metric_matches(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "q.sql",
                      "SELECT ROUND(SUM(amount) / 1.0, 0) AS revenue FROM orders "
                      "WHERE status = 'paid'")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "not_applicable"  # arithmetic inside: not plain
    doc = verify_file(shop, monkeypatch, "q.sql",
                      "SELECT ROUND(SUM(amount), 0) AS revenue FROM orders "
                      "WHERE status = 'paid'")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "pass"


def test_sqlite_total_is_an_aggregate(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "q.sql",
                      "SELECT TOTAL(amount) AS revenue FROM orders "
                      "WHERE status = 'paid'", "--connection", "lite")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "pass"


def test_metric_flag_wins(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "rev.sql",
                      "SELECT SUM(amount) AS revenue FROM orders "
                      "WHERE status = 'paid'", "--metric", "revenue")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "pass" and "output column" not in m["why"]


def test_no_metrics_folder_changes_nothing(tmp_path, monkeypatch):
    import json
    root = make_shop(tmp_path / "bare")
    _, out, _ = run_cli(["verify", "--sql", "SELECT SUM(amount) AS revenue "
                         "FROM orders", "--json"], monkeypatch, root)
    assert by_rule(json.loads(out), RC.METRIC) == []


def test_broken_metrics_folder_is_not_a_crash(shop, monkeypatch):
    (shop / "metrics" / "bad.yaml").write_text("metric: [", encoding="utf-8")
    doc = verify_file(shop, monkeypatch, "rev.sql",
                      "SELECT SUM(amount) AS revenue FROM orders")
    assert by_rule(doc, RC.METRIC)  # the good metrics still load


# -- the hook ------------------------------------------------------------------------
def hook(root, command):
    cfg = P.load_config(str(root)) or {}
    session: dict = {}
    return HQ.post_tool_use(str(root), cfg, session, command, str(root))


def test_hook_compares_a_metric_named_column(shop):
    out = hook(shop, "sqlite3 data/shop.sqlite \"SELECT SUM(amount) AS revenue "
                     "FROM orders\"")
    assert out and "[result/metric-reconciles]" in out
    assert "(metric:revenue, linked: an output column has its name)" in out


def test_hook_holds_a_dataset_file_to_its_key(shop):
    (shop / "models" / "orders_wide.sql").write_text(FANNED + "\n",
                                                     encoding="utf-8")
    out = hook(shop, "sqlite3 data/shop.sqlite < models/orders_wide.sql")
    assert out and "models/orders_wide.sql [result/duplicate-output-grain]" in out


def test_hook_is_quiet_on_a_row_level_metric_named_column(shop):
    (shop / "metrics" / "amount.yaml").write_text(
        "metric: amount\nkind: simple\ndataset: orders\n"
        "measure: {agg: sum, column: amount}\n", encoding="utf-8")
    out = hook(shop, "sqlite3 data/shop.sqlite \"SELECT id, amount FROM "
                     "orders WHERE status = 'paid'\"")
    assert not out or "metric-reconciles" not in out


def test_metrics_used_are_the_projects(shop):
    assert set(METRICS) <= set(P.load_metrics(str(shop)))


def test_round_inside_coalesce_keeps_its_tolerance(shop, monkeypatch):
    (shop / "metrics" / "avg_amount.yaml").write_text(
        "metric: avg_amount\nkind: simple\ndataset: orders\n"
        "measure: {agg: avg, column: amount}\n", encoding="utf-8")
    for sql in ("SELECT COALESCE(ROUND(AVG(amount)), 0) AS avg_amount FROM orders",
                "SELECT IFNULL(ROUND(AVG(amount)), 0) AS avg_amount FROM orders"):
        (m,) = by_rule(verify_file(shop, monkeypatch, "q.sql", sql), RC.METRIC)
        assert m["status"] == "pass", sql


def test_grouped_slice_the_metric_never_counts(shop, monkeypatch):
    sql = ("SELECT user_id, SUM(amount) AS revenue_by_user FROM orders "
           "WHERE status = 'failed' GROUP BY user_id")
    (m,) = by_rule(verify_file(shop, monkeypatch, "q.sql", sql), RC.METRIC)
    assert m["status"] == "not_applicable"
    assert m["why"].startswith("revenue_by_user counts no row in this slice")


def test_tolerance_adds_to_the_relative_one():
    from truequery.resultmetric import _same
    assert _same(1000000.01, 1000000.005, 0.005)
    assert _same(1e15 + 0.25, 1e15, 0.005)
    assert not _same(37.34, 37.2, 0.005)
    assert _same(0, None) and _same(None, 0) and not _same(5, None)


def test_groups_left_out_are_named(shop, monkeypatch):
    sql = ("SELECT user_id, SUM(amount) AS revenue_by_user FROM orders "
           "GROUP BY user_id")
    (m,) = by_rule(verify_file(shop, monkeypatch, "q.sql", sql), RC.METRIC)
    # user 3 has only a failed order (left out); user 4's lost order makes
    # its total differ (no paid filter): a true finding
    assert m["why"].startswith("1 of 3 groups (user_id) differ")
    assert "; 1 group it counts no row of left out" in m["why"]


def test_fix_offers_another_name(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "rev.sql",
                      "SELECT SUM(amount) AS revenue FROM orders")
    (m,) = by_rule(doc, RC.METRIC)
    assert "or give the column another name if it's a different measure" in m["fix"]
