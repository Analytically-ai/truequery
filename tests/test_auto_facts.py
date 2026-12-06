"""The grain and metric checks run without flags when the project declares
them: a `.sql` file named after a confirmed contract's dataset is held to
its key, and an output column named after a metric is compared with it.
Flags still win; nothing is guessed when it isn't declared."""

from __future__ import annotations

import pytest

from resultcheck_shop import by_rule, make_shop, run_cli
from test_result_metric import METRICS, ORDERS, add_metrics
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
    assert grain["why"].endswith("(grain from the orders_wide contract: the "
                                 "file is named after it)")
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
                            "(id), so its grain wasn't checked")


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


def test_dataset_flag_with_no_keys_is_not_overridden(shop, monkeypatch):
    (shop / "contracts" / "users.yaml").write_text(
        "version: 2\ndataset: users\ntable: users\nkeys: []\n"
        "grain: one row per user\n", encoding="utf-8")
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", FANNED,
                      "--dataset", "users")
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "not_applicable"


def test_draft_contract_gives_no_grain(shop, monkeypatch):
    (shop / "contracts" / "orders_wide.yaml").write_text(
        WIDE + "status: draft\n", encoding="utf-8")
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", FANNED)
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "not_applicable"


def test_grain_flag_wins(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "orders_wide.sql", FANNED,
                      "--grain", "id,sku")
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["status"] == "pass"
    assert "contract" not in grain["why"]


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
    assert m["why"].endswith("(metric revenue: an output column has its name)")


def test_metric_matching_is_a_pass(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "rev.sql",
                      "SELECT SUM(amount) AS revenue FROM orders "
                      "WHERE status = 'paid'")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "pass"


@pytest.mark.parametrize("sql", [
    "SELECT SUM(amount) AS total FROM orders",                 # no metric's name
    "SELECT COUNT(*) AS revenue FROM users",                   # not its dataset
    "SELECT SUM(amount) AS revenue, COUNT(*) AS paid_share FROM orders",  # two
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


def test_a_slice_the_metric_never_counts_says_so(shop, monkeypatch):
    doc = verify_file(shop, monkeypatch, "rev.sql",
                      "SELECT SUM(amount) AS revenue FROM orders "
                      "WHERE status = 'failed'")
    (m,) = by_rule(doc, RC.METRIC)
    assert "gives nothing (no row in this slice is one it counts)" in m["why"]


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
    assert "(metric revenue: an output column has its name)" in out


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
