"""`reconciles_with` in a contract: the owner declares which table or query
a dataset must agree with, and `verify --query`, the MCP tool and the hook
run `result/row-reconciliation` on the `.sql` files that build the
dataset (`built_by`, or named after it) with no flag. The relation has no
default; totals are exact unless the owner wrote a tolerance; no `init`
path ever writes the field. Each entry is its own declaration: a waiver
request or an owner's exception names exactly one."""

from __future__ import annotations

import inspect
import json
import os
from decimal import Decimal

import pytest

from resultcheck_shop import S, by_rule, make_shop, run_cli
from truequery import cli
from truequery import hookquery as HQ
from truequery import project as P
from truequery import reconcile as RN
from truequery import resultcheck as RC

ALL = "SELECT id, amount FROM orders"
PAID = "SELECT id, amount FROM orders WHERE status = 'paid'"
EXTRA = "SELECT id, amount FROM orders UNION ALL SELECT 999 AS id, 1 AS amount"
CITE = "(declared in contracts/order_summary.yaml reconciles_with by the owner)"
PAID_TOTAL = sum(o[2] for o in S.ORDERS if o[3] == "paid")
ALL_TOTAL = sum(o[2] for o in S.ORDERS)


def contract(entries: str, status: str = "") -> str:
    return ("version: 2\ndataset: order_summary\ngrain: one row per order\n"
            f"keys: [id]\n{status}reconciles_with:\n{entries}")


@pytest.fixture
def shop(tmp_path):
    root = make_shop(tmp_path / "p", default="lite", duck=False)
    (root / "contracts").mkdir()
    (root / "models").mkdir()
    return root


def declare(root, entries: str, status: str = ""):
    (root / "contracts" / "order_summary.yaml").write_text(
        contract(entries, status), encoding="utf-8")


def verify(root, monkeypatch, sql, name="models/order_summary.sql", *extra):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sql + "\n", encoding="utf-8")
    code, out, err = run_cli(["verify", "--query", name, "--json", *extra],
                             monkeypatch, root)
    doc = json.loads(out)
    return code, by_rule(doc, RC.RECONCILE), doc


def one(root, monkeypatch, sql, entries, **kw):
    declare(root, entries)
    code, recs, doc = verify(root, monkeypatch, sql, **kw)
    (rec,) = recs
    return code, rec


SUBSET = "  - {against: orders, relation: subset_of}\n"
SUPERSET = "  - {against: orders, relation: superset_of}\n"
EQUAL = "  - {against: orders, relation: equal, measures: [amount]}\n"


# -- the three relations, each way ---------------------------------------------
def test_equal_passes(shop, monkeypatch):
    code, rec = one(shop, monkeypatch, ALL, EQUAL)
    assert rec["status"] == "pass" and code == 0
    assert rec["severity"] == "warning"
    assert rec["why"] == ("order_summary and orders are equal on rows and keys "
                          "(id; the total of amount matches exactly), as declared in "
                          "contracts/order_summary.yaml reconciles_with by the "
                          "owner")


def test_equal_fails_naming_both_sides(shop, monkeypatch):
    code, rec = one(shop, monkeypatch, PAID, EQUAL)
    assert rec["status"] == "fail" and code == 1
    assert rec["why"] == (
        "order_summary has 4 rows and orders 6; 2 keys (id) of orders are not "
        "in order_summary; the total of amount differs (compared exactly, no "
        "tolerance declared), but the contract says order_summary and orders "
        f"are equal {CITE}")
    assert "do not edit it yourself" in rec["fix"]


def test_subset_of_passes(shop, monkeypatch):
    """subset_of: every key of THIS dataset (the file) is in `against`."""
    code, rec = one(shop, monkeypatch, PAID, SUBSET)
    assert rec["status"] == "pass" and code == 0
    assert rec["why"].startswith("order_summary is a subset of orders (id)")


def test_subset_of_fails(shop, monkeypatch):
    code, rec = one(shop, monkeypatch, EXTRA, SUBSET)
    assert rec["status"] == "fail" and code == 1
    assert rec["why"] == (
        "1 key (id) of order_summary is not in orders, but the contract says "
        "order_summary is a subset of orders: every key of order_summary is "
        f"in orders {CITE}")
    assert rec["metrics"]["left_only"] == 1
    assert "right_only" not in rec["metrics"]   # one direction only


def test_superset_of_passes(shop, monkeypatch):
    """superset_of: every key of `against` is in this dataset."""
    code, rec = one(shop, monkeypatch, EXTRA, SUPERSET)
    assert rec["status"] == "pass" and code == 0
    assert rec["why"].startswith("order_summary is a superset of orders (id)")


def test_superset_of_fails(shop, monkeypatch):
    code, rec = one(shop, monkeypatch, PAID, SUPERSET)
    assert rec["status"] == "fail" and code == 1
    assert rec["why"] == (
        "2 keys (id) of orders are not in order_summary, but the contract says "
        "order_summary is a superset of orders: every key of orders is in "
        f"order_summary {CITE}")
    assert rec["metrics"]["right_only"] == 2
    assert "left_only" not in rec["metrics"]


def test_the_same_file_and_table_each_way(shop, monkeypatch):
    """The direction is the owner's: the paid orders are a subset of
    orders, not a superset; all orders plus one are the other way round.
    (One entry per table: the same table again under its schema name.)"""
    declare(shop, SUBSET + SUPERSET.replace("orders", "main.orders"))
    _, recs, _ = verify(shop, monkeypatch, PAID)
    assert [r["status"] for r in recs] == ["pass", "fail"]
    _, recs, _ = verify(shop, monkeypatch, EXTRA)
    assert [r["status"] for r in recs] == ["fail", "pass"]


def test_against_a_sql_file(shop, monkeypatch):
    (shop / "models" / "paid.sql").write_text(PAID + ";\n", encoding="utf-8")
    code, rec = one(shop, monkeypatch, ALL,
                    "  - {against: models/paid.sql, relation: superset_of}\n")
    assert rec["status"] == "pass"
    code, rec = one(shop, monkeypatch, ALL,
                    "  - {against: models/paid.sql, relation: subset_of}\n")
    assert rec["status"] == "fail"
    assert rec["why"].startswith("2 keys (id) of order_summary are not in "
                                 "models/paid.sql")


# -- totals: exact unless the owner wrote a tolerance ---------------------------
PLUS_ONE = ("SELECT id, amount + 1 AS amount FROM orders "
            "WHERE status = 'paid'")   # 4 more than orders over the same keys


@pytest.mark.parametrize("tolerance,status", [
    ("", "fail"),
    (", tolerance: {abs: 4}", "pass"),
    (", tolerance: {abs: 3}", "fail"),
    (", tolerance: {rel: 0.001}", "pass"),
    (", tolerance: {rel: 0.0001}", "fail"),
    (", tolerance: {abs: 1, rel: 0.001}", "pass"),
])
def test_measures_exact_unless_tolerance(shop, monkeypatch, tolerance, status):
    entry = ("  - {against: orders, relation: subset_of, measures: [amount]"
             f"{tolerance}}}\n")
    code, rec = one(shop, monkeypatch, PLUS_ONE, entry)
    assert rec["status"] == status, rec["why"]
    if status == "fail":
        assert "the total of amount differs over the keys both have" in rec["why"]
        assert ("compared exactly, no tolerance declared" in rec["why"]) \
            == (tolerance == "")
        # Outside a declared tolerance says so; never "within".
        assert ("more than the declared tolerance, " in rec["why"]) \
            == (tolerance != "")
        assert "within" not in rec["why"]


def test_outside_the_tolerance_detail_line(shop, monkeypatch):
    declare(shop, "  - {against: orders, relation: subset_of, measures: "
                  "[amount], tolerance: {abs: 3}}\n")
    (shop / "models" / "order_summary.sql").write_text(PLUS_ONE + "\n",
                                                       encoding="utf-8")
    code, out, _ = run_cli(["verify", "--query", "models/order_summary.sql"],
                           monkeypatch, shop)
    assert code == 1
    assert ("the total of amount differs over the keys both have (more than "
            "the declared tolerance, abs 3)") in out
    assert "(difference 4; more than the declared tolerance, abs 3)" in out


def test_a_null_total_is_not_said_to_be_over_the_tolerance(shop, monkeypatch):
    declare(shop, "  - {against: orders, relation: subset_of, measures: "
                  "[amount], tolerance: {abs: 3}}\n")
    (shop / "models" / "order_summary.sql").write_text(
        "SELECT id, NULL AS amount FROM orders WHERE status = 'paid'\n",
        encoding="utf-8")
    code, out, _ = run_cli(["verify", "--query", "models/order_summary.sql"],
                           monkeypatch, shop)
    assert code == 1
    assert ("the total of amount differs over the keys both have (one total "
            "is NULL or not a number)") in out
    assert "more than the declared tolerance" not in out


def test_both_bounds_failed_say_and(shop, monkeypatch):
    code, rec = one(shop, monkeypatch, PLUS_ONE,
                    "  - {against: orders, relation: subset_of, measures: "
                    "[amount], tolerance: {abs: 3, rel: 0.0001}}\n")
    assert rec["status"] == "fail"
    assert "(more than the declared tolerance, abs 3 and rel 0.0001)" in rec["why"]


def test_a_relation_declared_the_wrong_way_gets_a_fix_that_doubts_it(
        shop, monkeypatch):
    """A correct query against a relation declared in the wrong direction:
    the fix must not tell the agent to bend the query to it."""
    code, rec = one(shop, monkeypatch, PAID, SUPERSET)   # PAID is a subset
    assert rec["status"] == "fail"
    assert rec["fix"] == (
        "check which is wrong: if the query drops or adds rows it should not, "
        "change its filters and joins; if the query is right, ask the owner "
        "whether reconciles_with in contracts/order_summary.yaml holds (its "
        "relation, against or keys may be wrong, or the data changed), and do "
        "not edit it yourself")


def test_subset_totals_are_over_the_keys_both_have(shop, monkeypatch):
    """orders has more rows than the paid file, but over the paid keys
    the totals agree: no failure from the rows the subset leaves out."""
    code, rec = one(shop, monkeypatch, PAID,
                    "  - {against: orders, relation: subset_of, "
                    "measures: [amount]}\n")
    assert rec["status"] == "pass"
    assert "the total of amount matches exactly over the keys both have" in rec["why"]


def test_totals_shown_on_stdout_only(shop, monkeypatch):
    declare(shop, EQUAL)
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    code, out, _ = run_cli(["verify", "--query", "models/order_summary.sql"],
                           monkeypatch, shop)
    assert code == 1
    assert (f"  total of amount: {PAID_TOTAL:,} in order_summary, {ALL_TOTAL:,} "
            f"in orders (difference {ALL_TOTAL - PAID_TOTAL:,}; compared "
            "exactly, no tolerance declared)") in out
    assert "  keys of orders not in order_summary (id; 2 keys): 104; 106" in out
    assert CITE in out.split("TrueQuery receipt")[1]   # the receipt cites it


def test_declared_same_units():
    same = RN.declared_same
    assert same(1, 1) and same(Decimal("1.50"), 1.5) and same(None, None)
    assert not same(0.1 + 0.2, 0.3)            # exact: no silent tolerance
    assert same(0.1 + 0.2, 0.3, {"rel": 1e-9})
    assert not same(None, 0) and not same(10, 11)
    assert same(10, 11, {"abs": 1}) and not same(10, 12, {"abs": 1})
    assert same(100, 101, {"rel": 0.01}) and not same(100, 102, {"rel": 0.01})
    assert not same(True, 1)                   # a bool isn't a number here


def test_flag_mode_keeps_its_own_comparison():
    """`verify --reconcile` is unchanged: floats within 1e-9 are the same."""
    assert RN.same_total(0.1 + 0.2, 0.3)


# -- the contract field ---------------------------------------------------------
@pytest.mark.parametrize("entry,message", [
    ("  - {against: orders}\n", "relation is required"),
    ("  - {against: orders, relation: null}\n", "relation is required"),
    ("  - {against: orders, relation: subset}\n",
     "relation must be one of ['equal', 'subset_of', 'superset_of']"),
    ("  - {relation: equal}\n", "against is required"),
    ("  - {against: ../x.sql, relation: equal}\n", "must be a .sql file inside"),
    ("  - {against: /etc/x.sql, relation: equal}\n", "must be a .sql file inside"),
    ("  - {against: 'orders; DROP TABLE x', relation: equal}\n",
     "must be a table name"),
    ("  - {against: orders, relation: equal, keys: ['id; x']}\n",
     "keys takes plain column names"),
    ("  - {against: orders, relation: equal, measures: [a, A]}\n",
     "names a column twice"),
    ("  - {against: orders, relation: equal, tolerance: {abs: 1}}\n",
     "tolerance applies to measures only"),
    ("  - {against: orders, relation: equal, measures: [amount], "
     "tolerance: {abs: -1}}\n", "tolerance.abs must be a number, 0 or more"),
    ("  - {against: orders, relation: equal, measures: [amount], "
     "tolerance: {pct: 1}}\n", "tolerance has unknown keys"),
    ("  - {against: orders, relation: equal, keyz: [id]}\n", "unknown keys"),
])
def test_bad_entries_are_validation_errors(shop, monkeypatch, entry, message):
    declare(shop, entry)
    contracts, problems = P.load_contracts_reporting(str(shop))
    assert "order_summary" not in contracts
    assert any(message in p and "reconciles_with[0]" in p
               for p in problems), problems
    code, out, err = run_cli(["contract", "validate"], monkeypatch, shop)
    assert code != 0 and message in out + err


def test_keys_default_needs_a_contract_key(shop):
    (shop / "contracts" / "order_summary.yaml").write_text(
        "version: 2\ndataset: order_summary\ngrain: one row per order\n"
        "keys: []\nreconciles_with:\n" + SUBSET, encoding="utf-8")
    _, problems = P.load_contracts_reporting(str(shop))
    assert any("keys are needed" in p for p in problems)


def test_json_schema_matches_the_validator():
    jsonschema = pytest.importorskip("jsonschema")
    import yaml
    from pathlib import Path
    schema = json.loads((Path(RC.__file__).parent / "schemas"
                         / "contract-v2.schema.json").read_text())
    check = jsonschema.Draft202012Validator(schema)
    good = yaml.safe_load(contract(
        "  - {against: raw.orders, relation: subset_of, keys: [id], "
        "measures: [amount], tolerance: {abs: 0.01}}\n"
        "  - {against: models/x.sql, relation: superset_of}\n"))
    assert not list(check.iter_errors(good))
    for entry in ("  - {against: orders}\n",
                  "  - {against: orders, relation: subset}\n",
                  "  - {against: ../x.sql, relation: equal}\n",
                  "  - {against: orders, relation: equal, tolerance: {abs: 1}}\n"):
        assert list(check.iter_errors(yaml.safe_load(contract(entry)))), entry


# -- when it runs, and when it doesn't -------------------------------------------
def test_a_draft_contract_runs_nothing(shop, monkeypatch):
    declare(shop, SUPERSET, status="status: draft\ninferred_from: a sample\n")
    _, recs, doc = verify(shop, monkeypatch, PAID)
    assert recs == []
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["why"].endswith("so its key isn't used as the grain and its "
                                 "reconciles_with comparisons don't run")


def test_a_file_built_by_leaves_out_says_its_comparisons_did_not_run(
        shop, monkeypatch):
    (shop / "contracts" / "order_summary.yaml").write_text(
        contract(SUPERSET).replace("keys: [id]\n", "keys: [id]\nbuilt_by: "
                                   "[models/paid_orders.sql]\n"),
        encoding="utf-8")
    _, recs, doc = verify(shop, monkeypatch, PAID)
    assert recs == []
    (grain,) = by_rule(doc, RC.GRAIN)
    assert grain["why"] == (
        "built_by in the order_summary contract does not list this file, so "
        "no grain was checked against its key and its reconciles_with "
        "comparisons didn't run")


def test_a_file_under_tests_runs_nothing(shop, monkeypatch):
    declare(shop, SUPERSET)
    _, recs, _ = verify(shop, monkeypatch, PAID, "tests/order_summary.sql")
    assert recs == []


def test_a_file_reading_its_namesake_runs_nothing(shop, monkeypatch):
    (shop / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\ngrain: one row per order\nkeys: [id]\n"
        "reconciles_with:\n  - {against: order_items, relation: equal}\n",
        encoding="utf-8")
    _, recs, _ = verify(shop, monkeypatch, PAID, "models/orders.sql")
    assert recs == []


def test_other_file_names_run_nothing(shop, monkeypatch):
    declare(shop, SUPERSET)
    _, recs, _ = verify(shop, monkeypatch, PAID, "models/answer.sql")
    assert recs == []


def test_a_grain_flag_does_not_turn_it_off(shop, monkeypatch):
    declare(shop, SUPERSET)
    _, recs, _ = verify(shop, monkeypatch, PAID, "models/order_summary.sql",
                        "--grain", "id")
    assert [r["status"] for r in recs] == ["fail"]


def test_against_through_a_link_out_of_the_project(shop, monkeypatch, tmp_path):
    outside = tmp_path / "outside.sql"
    outside.write_text(ALL + "\n", encoding="utf-8")
    try:
        os.symlink(outside, shop / "models" / "link.sql")
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    code, rec = one(shop, monkeypatch, PAID,
                    "  - {against: models/link.sql, relation: subset_of}\n")
    assert rec["status"] == "not_verified" and code == 0
    assert "models/link.sql is outside the project" in rec["why"]
    assert rec["why"].endswith(CITE)


def test_a_missing_table_or_column_is_not_verified(shop, monkeypatch):
    code, rec = one(shop, monkeypatch, PAID,
                    "  - {against: no_such_table, relation: subset_of}\n")
    assert rec["status"] == "not_verified"
    code, rec = one(shop, monkeypatch, PAID,
                    "  - {against: order_items, relation: subset_of}\n")
    assert rec["status"] == "not_verified"
    assert rec["why"] == (
        "order_summary vs order_items not decided: order_items has no column "
        "id (it has order_id, sku, qty) " + CITE)
    code, rec = one(shop, monkeypatch, PAID,
                    "  - {against: orders, relation: subset_of, "
                    "measures: [qty]}\n")
    assert rec["status"] == "not_verified"
    assert "has no column qty" in rec["why"]


def test_a_result_without_the_key_is_not_applicable(shop, monkeypatch):
    """As for the grain taken from the file's name: a result without the
    contract's key may not build the dataset, so nothing is claimed."""
    code, rec = one(shop, monkeypatch,
                    "SELECT status, SUM(amount) AS amount FROM orders "
                    "GROUP BY status", SUPERSET)
    assert rec["status"] == "not_applicable" and code == 0
    assert rec["why"] == ("the result doesn't return the key of the "
                          "order_summary contract this file is named after "
                          "(id), so reconciles_with (orders) wasn't checked")


def test_budget_used_up_is_not_verified(shop, monkeypatch):
    declare(shop, SUPERSET)
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (1,))
    code, recs, doc = verify(shop, monkeypatch, PAID)
    (rec,) = recs
    assert rec["status"] == "not_verified"
    assert "budget of 1 extra query" in rec["why"]


def test_time_cap_is_not_verified(shop, monkeypatch):
    declare(shop, SUBSET)
    monkeypatch.setattr(RC.Runner, "left_ms", lambda self: 0)
    _, recs, _ = verify(shop, monkeypatch, PAID)
    (rec,) = recs
    assert rec["status"] == "not_verified"
    assert "time cap was used up" in rec["why"]


def test_a_plain_ignore_does_not_hide_a_declared_comparison(shop, monkeypatch):
    """reconciles_with is the owner's declaration: an ignore without
    --declaration covers verify --reconcile's comparisons only."""
    declare(shop, SUPERSET)
    verify(shop, monkeypatch, PAID)
    code, out, err = run_cli(["ignore", "add", RC.RECONCILE,
                              "models/order_summary.sql:1", "--reason",
                              "owner: the summary keeps paid orders only"],
                             monkeypatch, shop)
    assert code == 0, err
    assert "covers verify --reconcile's comparisons only" in out
    code, out, _ = run_cli(["verify", "--query", "models/order_summary.sql"],
                           monkeypatch, shop)
    assert code == 1
    assert "Ignored      " not in out
    assert f"Found        1 warning ({RC.RECONCILE}" in out


# -- what's kept: counts, never values -------------------------------------------
def test_evidence_session_and_json_hold_no_values(shop, monkeypatch):
    declare(shop, EQUAL)
    code, recs, doc = verify(shop, monkeypatch, PAID)
    assert recs[0]["status"] == "fail"
    kept = [(shop / ".truequery" / "evidence.jsonl").read_text("utf-8"),
            (shop / ".truequery" / "session.json").read_text("utf-8"),
            json.dumps(doc)]
    for text in kept:
        for value in (str(ALL_TOTAL), f"{ALL_TOTAL:,}", str(PAID_TOTAL),
                      f"{PAID_TOTAL:,}", "104; 106"):
            assert value not in text
    record = json.loads(kept[0].splitlines()[-1])
    (check,) = [c for c in record["checks"] if c["rule"] == RC.RECONCILE]
    assert check["status"] == "fail"
    assert check["metrics"]["right_only"] == 2
    assert check["metrics"]["totals_equal"] == {"amount": False}
    assert "totals" not in check["metrics"] and "examples" not in check["metrics"]


def test_pii_keys_are_not_shown(shop, monkeypatch):
    (shop / "contracts" / "order_summary.yaml").write_text(
        "version: 2\ndataset: order_summary\ngrain: one row per order\n"
        "keys: [id]\ncolumns:\n  id: {type: integer, pii: true}\n"
        "  amount: {type: integer}\nreconciles_with:\n" + SUPERSET,
        encoding="utf-8")
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    code, out, _ = run_cli(["verify", "--query", "models/order_summary.sql"],
                           monkeypatch, shop)
    assert code == 1
    assert "104; 106" not in out
    assert "examples not shown: a key column is personal data (pii)" in out


# -- the hook --------------------------------------------------------------------
def hook(root, command, session=None):
    cfg = P.load_config(str(root)) or {}
    return HQ.post_tool_use(str(root), cfg, {} if session is None else session,
                            command, str(root))


def test_hook_says_the_finding_with_the_citation(shop):
    declare(shop, SUPERSET)
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    out = hook(shop, "sqlite3 data/shop.sqlite < models/order_summary.sql")
    assert out
    assert (f"[TrueQuery] models/order_summary.sql [{RC.RECONCILE}] 2 keys (id) "
            "of orders are not in order_summary, but the contract says "
            "order_summary is a superset of orders") in out
    assert CITE in out


def test_hook_is_quiet_when_it_holds(shop):
    declare(shop, SUBSET)
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    session: dict = {}
    out = hook(shop, "sqlite3 data/shop.sqlite < models/order_summary.sql",
               session)
    assert out is None
    entry = session["result_checks"]["models/order_summary.sql"]
    assert entry["open_findings"] == [] and not entry.get("capped")


def test_hook_time_cap_is_never_a_pass(shop, monkeypatch):
    declare(shop, SUBSET)
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    monkeypatch.setattr(RC.Runner, "left_ms", lambda self: 0)
    session: dict = {}
    out = hook(shop, "sqlite3 data/shop.sqlite < models/order_summary.sql",
               session)
    assert out is None
    assert "models/order_summary.sql" not in session.get("result_checks", {})
    assert session["result_skipped"]["models/order_summary.sql"]["reason"] \
        == HQ.SKIP_WORDS["a cap stopped a check"]


def test_hook_undecided_reconcile_is_never_a_pass(shop):
    declare(shop, "  - {against: order_items, relation: subset_of}\n")
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    session: dict = {}
    assert hook(shop, "sqlite3 data/shop.sqlite < models/order_summary.sql",
                session) is None
    assert "models/order_summary.sql" not in session.get("result_checks", {})
    assert session["result_skipped"]["models/order_summary.sql"]["reason"] \
        == HQ.SKIP_WORDS["a declared reconcile undecided"]


# -- init never writes it ---------------------------------------------------------
def test_no_init_or_scaffold_code_writes_reconciles_with():
    from truequery import fromdb, initfrom, scaffold
    for module in (initfrom, fromdb, scaffold):
        assert "reconciles_with" not in inspect.getsource(module), module
    for fn in (P.seed_contracts, P.seed_plan):
        assert "reconciles_with" not in inspect.getsource(fn)


def test_init_from_files_and_db_and_scaffold_never_emit_it(shop, monkeypatch):
    (shop / "d").mkdir()
    (shop / "d" / "order_summary.csv").write_text(
        "id,amount\n101,5000\n102,2500\n", encoding="utf-8")
    monkeypatch.chdir(shop)
    assert cli.main(["init", "--from", "d"]) == 0
    assert cli.main(["init", "--from-db", "lite"]) == 0
    assert cli.main(["scaffold", "order_summary", "--out",
                     str(shop / "gen")]) == 0
    written = [p for p in shop.rglob("*") if p.is_file()
               and p.suffix in (".yaml", ".yml", ".py", ".md")]
    assert any(p.parent.name == "contracts" for p in written)
    for path in written:
        assert "reconciles_with" not in path.read_text("utf-8"), path


def test_float_rounding_is_named_not_hidden(shop, monkeypatch):
    """Exact means exact, also for floats; a difference that is only
    rounding says so and points at the tolerance."""
    code, rec = one(shop, monkeypatch,
                    "SELECT id, amount * (1 + 1e-12) AS amount FROM orders",
                    EQUAL)
    assert rec["status"] == "fail"
    assert rec["why"].startswith(
        "the total of amount differs only by floating-point rounding (under "
        "one part in a billion; compared exactly, no tolerance declared), but "
        "the contract says order_summary and orders are equal")
    # The advice fits a rounding-size difference: no "filters and joins".
    assert "filters and joins" not in rec["fix"]
    assert "declare a tolerance (for example tolerance: {rel: 1.0e-9})" \
        in rec["fix"]
    code, rec = one(shop, monkeypatch,
                    "SELECT id, amount * (1 + 1e-12) AS amount FROM orders",
                    "  - {against: orders, relation: equal, measures: [amount], "
                    "tolerance: {rel: 1.0e-9}}\n")
    assert rec["status"] == "pass"


def test_a_tolerance_yaml_reads_as_text_says_how_to_write_it(shop):
    declare(shop, "  - {against: orders, relation: equal, measures: [amount], "
                  "tolerance: {rel: 1e-9}}\n")
    _, problems = P.load_contracts_reporting(str(shop))
    assert any("tolerance.rel ('1e-9') is read as text" in p for p in problems)


def test_an_invalid_contract_is_named_in_the_receipt(shop, monkeypatch):
    """A missing relation leaves the contract out; verify --query says so
    instead of passing quietly."""
    declare(shop, "  - {against: orders}\n")
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    code, out, _ = run_cli(["verify", "--query", "models/order_summary.sql"],
                           monkeypatch, shop)
    assert ("Not checked  result/duplicate-output-grain on "
            "models/order_summary.sql: contracts/order_summary.yaml, which this "
            "file is named after, is not valid (reconciles_with[0]: relation is "
            "required") in out
    assert ("so its key wasn't used as the grain and its reconciles_with "
            "comparisons didn't run") in out
    code, recs, doc = verify(shop, monkeypatch, PAID)
    assert recs == []


def test_an_invalid_contract_built_by_names_is_said_on_its_own_line(
        shop, monkeypatch):
    """A file not named after the contract: the waivers' own line."""
    declare(shop, "  - {against: orders}\n")
    (shop / "models" / "paid.sql").write_text(PAID + "\n", encoding="utf-8")
    code, out, _ = run_cli(["verify", "--query", "models/paid.sql"],
                           monkeypatch, shop)
    assert ("Not checked  contracts/order_summary.yaml is not valid "
            "(reconciles_with[0]: relation is required") in out
    assert "its key, reconciles_with and exceptions weren't used" in out


def test_a_trailing_comment_does_not_break_the_comparison(shop, monkeypatch):
    code, rec = one(shop, monkeypatch, PAID + "  -- paid only", SUBSET)
    assert rec["status"] == "pass"


def test_over_mcp_with_no_flag(shop):
    from truequery import mcp_server
    declare(shop, SUPERSET)
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    srv = mcp_server.MCPServer(root=str(shop))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_verify_query",
                   "arguments": {"path": "models/order_summary.sql"}}})
    text = resp["result"]["content"][0]["text"]
    assert not resp["result"]["isError"]
    assert text.splitlines()[0].startswith("findings reported")
    assert (f"[{RC.RECONCILE}] 2 keys (id) of orders are not in order_summary"
            in text)
    assert CITE in text


# -- review fixes: the budget, the time cap and the hook ----------------------------
# Six comparisons: one entry per table or query, so two tables and four
# copies of the orders query (`six_sides` writes them).
SIX_SIDES = ("orders", "main.orders", "models/all1.sql", "models/all2.sql",
             "models/all3.sql", "models/all4.sql")
SIX = "".join(f"  - {{against: {t}, relation: subset_of, measures: [amount]}}\n"
              for t in SIX_SIDES)


def six_sides(root):
    for side in SIX_SIDES[2:]:
        (root / side).write_text(ALL + "\n", encoding="utf-8")


def core(doc):
    return {c["rule"]: (c["status"], c["why"]) for c in doc["result_checks"]
            if c["rule"] != RC.RECONCILE}


def test_declared_comparisons_never_starve_the_core_checks(shop, monkeypatch):
    """Six declared comparisons: every core check ends as it does with
    none declared; the comparisons run on what is left."""
    declare(shop, SUBSET)
    _, _, alone = verify(shop, monkeypatch, PAID)
    six_sides(shop)
    declare(shop, SIX)
    _, recs, doc = verify(shop, monkeypatch, PAID)
    assert core(doc) == core(alone)
    assert len(recs) == 6
    record = json.loads((shop / ".truequery" / "evidence.jsonl")
                        .read_text("utf-8").splitlines()[-1])
    purposes = [q["purpose"] for q in record["queries"][1:]]
    first = next(i for i, p in enumerate(purposes) if p.startswith(RC.RECONCILE))
    assert all(p.startswith(RC.RECONCILE) for p in purposes[first:])


def test_a_small_budget_leaves_the_comparison_undecided_not_the_core(
        shop, monkeypatch):
    declare(shop, SUBSET)
    _, _, alone = verify(shop, monkeypatch, PAID)
    used = json.loads((shop / ".truequery" / "evidence.jsonl").read_text(
        "utf-8").splitlines()[-1])["probes"]["probes"]
    six_sides(shop)
    declare(shop, SIX)
    # What the core checks and one comparison used, minus one: the core
    # checks still get theirs (they run first), no comparison finishes.
    budget = used - 1
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (budget,))
    _, recs, doc = verify(shop, monkeypatch, PAID)
    assert all(r["status"] == "not_verified" for r in recs)
    # The budget sentence is said once per comparison, not once per query.
    assert all(r["why"].count("budget of") == 1 for r in recs)


def test_subset_relations_skip_the_distinct_key_counts(shop, monkeypatch):
    declare(shop, SUBSET + EQUAL.replace("orders", "main.orders"))
    _, recs, _ = verify(shop, monkeypatch, PAID)
    record = json.loads((shop / ".truequery" / "evidence.jsonl")
                        .read_text("utf-8").splitlines()[-1])
    assert not any("distinct keys" in q["purpose"] for q in record["queries"])
    assert all("left_keys" not in r["metrics"] for r in recs)


class HookArgs:
    harness, event, log_file, scope = "claude", "auto", None, "project"


def hook_event(root, monkeypatch, payload):
    import io
    from truequery import hook as H
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(H, "read_stdin", lambda timeout=5.0: json.dumps(payload))
    out = io.StringIO()
    monkeypatch.setattr(H.sys, "stdout", out)
    H.main(HookArgs())
    monkeypatch.setattr(H.sys, "stdout", H.sys.__stdout__)
    text = out.getvalue()
    if not text.strip():
        return ""
    doc = json.loads(text)
    return doc.get("reason") or (doc.get("hookSpecificOutput") or {}).get(
        "additionalContext") or ""


RUN = "sqlite3 data/shop.sqlite < models/order_summary.sql"


def hook_session(root):
    path = root / ".truequery" / "session.json"
    return json.loads(path.read_text()) if path.exists() else {}


@pytest.mark.parametrize("stopper", ["time", "undecided"])
def test_hook_does_not_rerun_a_stopped_text_and_stop_still_names_it(
        shop, monkeypatch, stopper):
    if stopper == "time":
        declare(shop, SUBSET)
        monkeypatch.setattr(RC.Runner, "left_ms", lambda self: 0)
    else:
        declare(shop, "  - {against: order_items, relation: subset_of}\n")
    rel = "models/order_summary.sql"
    (shop / rel).write_text(PAID + "\n", encoding="utf-8")
    hook_event(shop, monkeypatch, {"hook_event_name": "PostToolUse",
                                   "tool_name": "Write",
                                   "tool_input": {"file_path": str(shop / rel)}})
    calls = []
    real = HQ._run_check
    monkeypatch.setattr(HQ, "_run_check",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    bash = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
            "tool_input": {"command": RUN}}
    assert hook_event(shop, monkeypatch, bash) == ""
    assert len(calls) == 1
    assert rel not in hook_session(shop).get("result_checks", {})
    hook_event(shop, monkeypatch, bash)           # same text again
    assert len(calls) == 1                         # not re-run
    text = hook_event(shop, monkeypatch, {"hook_event_name": "Stop"})
    # It ran: Stop says what stopped it, not that it never ran.
    assert "wasn't run against the data" not in text
    assert f"[TrueQuery] {rel} ran against the data, but " in text
    if stopper == "time":
        assert "a time or query limit, or a failed query, stopped" in text
        assert f"run `truequery verify --query {rel}` to see which" in text
    else:
        assert "reconciles_with was not decided" in text
        assert "running the query again will not decide it" in text


def test_hook_reruns_once_the_text_changes(shop, monkeypatch):
    declare(shop, SUBSET)
    rel = "models/order_summary.sql"
    (shop / rel).write_text(PAID + "\n", encoding="utf-8")
    monkeypatch.setattr(RC.Runner, "left_ms", lambda self: 0)
    session: dict = {}
    hook(shop, RUN, session)
    assert rel in session["result_skipped"]
    monkeypatch.undo()
    (shop / rel).write_text(PAID + " ORDER BY id\n", encoding="utf-8")
    hook(shop, RUN, session)
    assert session["result_checks"][rel]["open_findings"] == []


# -- review fixes: the receipt, wording ---------------------------------------------
def test_verify_records_an_undecided_comparison_as_not_decided(shop, monkeypatch):
    declare(shop, "  - {against: models/missing.sql, relation: superset_of}\n")
    rel = "models/order_summary.sql"
    verify(shop, monkeypatch, ALL)
    entry = hook_session(shop)["result_checks"][rel]
    assert entry["undecided"] is True and entry["open_findings"] == []
    from truequery import hook as H
    summary = H.result_check_summary(str(shop), [rel],
                                     P.load_config(str(shop)))
    assert summary["checked"] == []
    # Re-running won't decide it: the advice is the contract, not verify.
    assert summary["not_checked"] == [{
        "file": rel, "action": False, "reason": H.UNDECIDED_ADVICE}]
    _, receipt, _ = run_cli(["review", rel], monkeypatch, shop)
    line = next(ln for ln in receipt.splitlines()
                if ln.startswith("Not checked  results against the data"))
    assert "check that its against and keys in the contract" in line
    assert "run `truequery verify --query <file>`" not in line


def test_key_types_that_differ_are_named(shop, monkeypatch):
    import sqlite3
    con = sqlite3.connect(shop / "data" / "shop.sqlite")
    con.execute("CREATE TABLE orders_txt (id TEXT, amount INTEGER)")
    con.executemany("INSERT INTO orders_txt VALUES (?, ?)",
                    [(str(o[0]), o[2]) for o in S.ORDERS])
    con.commit()
    con.close()
    code, rec = one(shop, monkeypatch, ALL,
                    "  - {against: orders_txt, relation: equal}\n")
    assert rec["status"] == "fail"
    assert rec["why"].startswith(
        "the key types differ: id is integer in order_summary and text in "
        "orders_txt, so keys that look the same do not match: 6 keys (id) of "
        "order_summary are not in orders_txt (all match when compared as "
        "text); 6 keys (id) of orders_txt are not in order_summary (all match "
        "when compared as text), but the contract says order_summary and "
        "orders_txt are equal")
    # Which type is right is the owner's call; a cast is one option.
    assert rec["fix"] == (
        "ask the owner which type id should have (integer in order_summary, "
        "text in orders_txt) and do not change it before they answer; if it "
        "is text, one option is a cast in the query, for example CAST(id AS "
        "TEXT) AS id")


def test_the_null_key_note_names_its_comparison(shop, monkeypatch):
    """Two comparisons each leave NULL keys out: each note says which."""
    import sqlite3
    con = sqlite3.connect(shop / "data" / "shop.sqlite")
    con.execute("CREATE TABLE orders_n AS SELECT id, amount FROM orders")
    con.execute("INSERT INTO orders_n VALUES (NULL, 1)")
    con.commit()
    con.close()
    declare(shop, "  - {against: orders_n, relation: subset_of}\n"
                  "  - {against: orders, relation: subset_of}\n")
    _, recs, _ = verify(shop, monkeypatch, ALL + " UNION ALL SELECT NULL, 2")
    first, second = recs
    assert first["why"].endswith(
        "; 1 row of order_summary and 1 row of orders_n with a NULL key (id) "
        "left out of the comparison of order_summary with orders_n")
    assert second["why"].endswith(
        "; 1 row of order_summary with a NULL key (id) left out of the "
        "comparison of order_summary with orders")


def test_superset_with_totals_that_differ_blames_the_totals(shop, monkeypatch):
    code, rec = one(shop, monkeypatch,
                    "SELECT id, amount + 1 AS amount FROM orders",
                    "  - {against: orders, relation: superset_of, "
                    "measures: [amount]}\n")
    assert rec["status"] == "fail"
    assert rec["why"] == (
        "the total of amount differs over the keys both have (compared "
        "exactly, no tolerance declared), but the contract says the total of "
        f"amount in order_summary and orders agree over the keys both have {CITE}")


def test_float_values_show_the_gap():
    assert RN._value_text(0.1 + 0.2, 0.3) == ("0.30000000000000004", "0.3")
    assert RN._diff_text(0.1 + 0.2, 0.3) == "4e-17"
    assert RN._diff_text(25599, 23800) == "1,799"


def test_several_passes_cite_the_contract_once(shop, monkeypatch):
    declare(shop, SUBSET + "  - {against: main.orders, relation: subset_of}\n")
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    code, out, _ = run_cli(["verify", "--query", "models/order_summary.sql"],
                           monkeypatch, shop)
    result = next(ln for ln in out.splitlines() if ln.startswith("Result  "))
    assert result.count("declared in") == 1
    assert ("order_summary is a subset of orders (id), order_summary is a "
            "subset of main.orders (id), all as declared in "
            "contracts/order_summary.yaml reconciles_with by the owner") in result


def test_against_the_file_itself_is_refused(shop):
    declare(shop, "  - {against: models/order_summary.sql, relation: equal}\n")
    _, problems = P.load_contracts_reporting(str(shop))
    assert any("is named after this dataset" in p for p in problems)


def test_hook_says_once_that_the_contract_is_not_valid(shop):
    declare(shop, "  - {against: orders}\n")
    (shop / "models" / "order_summary.sql").write_text(PAID + "\n",
                                                       encoding="utf-8")
    session: dict = {}
    out = hook(shop, RUN, session)
    assert ("[TrueQuery] contracts/order_summary.yaml is not valid "
            "(reconciles_with[0]: relation is required") in out
    assert "its key, reconciles_with and exceptions weren't used" in out
    (shop / "models" / "order_summary.sql").write_text(PAID + " ORDER BY id\n",
                                                       encoding="utf-8")
    assert not hook(shop, RUN, session)


def test_mcp_first_line_counts_declared_comparisons():
    from truequery import mcp_server as M
    rules = list(RC.RULES)
    nc = "".join(f"Not checked  {r} on q.sql: why\n" for r in rules)
    passed = ("TrueQuery receipt\nResult       q.sql on db (sqlite): x is a "
              "subset of y (id), as declared …\n" + nc
              + f"Not checked  {RC.RECONCILE} on q.sql: why\n")
    assert not M._database_status("truequery_verify_query", 0, passed, "")[0] \
        .startswith("nothing checked")
    nothing = ("TrueQuery receipt\n" + nc
               + f"Not checked  {RC.RECONCILE} on q.sql: why\n")
    assert M._database_status("truequery_verify_query", 0, nothing, "")[0] \
        .startswith("nothing checked")


def test_receipt_item_says_a_comparison_was_not_decided():
    from truequery import report as RP
    assert RP._result_item({"file": "m.sql", "by": "verify",
                            "open_findings": ["result/empty-result"],
                            "undecided": True}) == (
        "m.sql (by verify --query, open: result/empty-result; a "
        "reconciles_with comparison wasn't decided)")


git = pytest.mark.skipif(__import__("shutil").which("git") is None,
                         reason="git not installed")


def commit_all(root):
    import subprocess
    run = dict(cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "init", "-q"], **run)
    subprocess.run(["git", "add", "-A"], **run)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
                   **run)


# -- rebased on declared waivers: one declaration per entry ------------------------
# Two comparisons that both fail on the paid orders: each is its own
# declaration, and a request or an exception names exactly one.
TWO = ("  - {against: orders, relation: superset_of}\n"
       "  - {against: main.orders, relation: equal}\n")
ID_ORDERS = "contract:order_summary:reconciles_with:orders"
ID_MAIN = "contract:order_summary:reconciles_with:main.orders"
REL = "models/order_summary.sql"


def plain(root, monkeypatch, *extra):
    return run_cli(["verify", "--query", REL, *extra], monkeypatch, root)


def request(root, monkeypatch, decl, reason="user: paid orders only"):
    return run_cli(["ignore", "add", RC.RECONCILE, f"{REL}:1", "--reason",
                    reason, "--declaration", decl], monkeypatch, root)


def test_each_entry_carries_its_own_declaration_id(shop, monkeypatch):
    declare(shop, TWO)
    code, recs, doc = verify(shop, monkeypatch, PAID)
    assert code == 1
    assert [r["metrics"]["declaration"] for r in recs] == [ID_ORDERS, ID_MAIN]
    _, out, _ = plain(shop, monkeypatch)
    assert f"({ID_ORDERS}) (fix:" in out and f"({ID_MAIN}) (fix:" in out


def test_a_request_for_one_entry_leaves_every_failure_open(shop, monkeypatch):
    declare(shop, TWO)
    verify(shop, monkeypatch, PAID)
    code, out, err = request(shop, monkeypatch, ID_ORDERS)
    assert code == 0, err
    assert out.startswith(f"waiver requested with truequery ignore add: "
                          f"{RC.RECONCILE} on {REL}:1 for {ID_ORDERS} (reason "
                          "recorded), not approved by the owner")
    assert ("under `exceptions:` in contracts/order_summary.yaml with check: "
            "reconciles_with:orders.") in out
    code, recs, doc = verify(shop, monkeypatch, PAID)
    assert code == 1                                 # nothing hidden
    assert [r["status"] for r in recs] == ["fail", "fail"]
    assert doc["waiver_requests"] == [{
        "rule": RC.RECONCILE, "declaration": ID_ORDERS,
        "reason": "user: paid orders only"}]
    code, out, _ = plain(shop, monkeypatch)
    assert code == 1
    assert (f"({ID_ORDERS}; waiver requested with truequery ignore add, not approved by the owner) "
            "(fix:") in out
    assert f"({ID_MAIN}) (fix:" in out               # the other one: untouched
    assert f"Found        2 warnings ({RC.RECONCILE}" in out
    waivers = [ln for ln in out.splitlines() if ln.startswith("Waiver")]
    assert waivers == [f"Waiver       {RC.RECONCILE} on {REL} ({ID_ORDERS}): "
                       "waiver requested with truequery ignore add, not approved by the owner: user: "
                       "paid orders only"]
    assert "Ignored" not in out


def test_a_request_is_stored_as_the_contract_writes_the_entry(shop, monkeypatch):
    declare(shop, TWO)
    verify(shop, monkeypatch, PAID)
    code, _, err = request(shop, monkeypatch,
                           "contract:ORDER_SUMMARY:reconciles_with:ORDERS")
    assert code == 0, err
    stored = json.loads((shop / ".truequery" / "ignores.json")
                        .read_text("utf-8"))["ignores"]
    assert [e["declaration"] for e in stored] == [ID_ORDERS]


def test_a_request_for_an_entry_that_is_not_declared_is_refused(
        shop, monkeypatch):
    declare(shop, TWO)
    verify(shop, monkeypatch, PAID)
    code, _, err = request(shop, monkeypatch,
                           "contract:order_summary:reconciles_with:raw.orders")
    assert code == 2
    assert ("the order_summary contract has no reconciles_with entry against "
            f"raw.orders (its entries: {ID_ORDERS}, {ID_MAIN})") in err
    code, _, err = request(shop, monkeypatch,
                           "contract:order_summary:reconciles_with:orders;x")
    assert code == 2 and "not a declaration id" in err


def test_the_hook_says_the_request_and_keeps_both_open(shop, monkeypatch):
    declare(shop, TWO)
    (shop / REL).write_text(PAID + "\n", encoding="utf-8")
    assert request(shop, monkeypatch, ID_MAIN)[0] == 0
    session: dict = {}
    out = hook(shop, RUN, session)
    assert f"({ID_MAIN}; waiver requested with truequery ignore add, not approved by the owner)" in out
    assert f"({ID_ORDERS})" in out
    assert session["result_checks"][REL]["open_findings"] == [RC.RECONCILE]
    assert session["result_checks"][REL]["requested"] == [
        {"rule": RC.RECONCILE, "declaration": ID_MAIN}]


def exception(check, expires="2099-01-01", files=""):
    return (f"exceptions:\n  - check: {check}\n    reason: \"Dana: the summary "
            f"keeps paid orders\"\n    expires: {expires}\n{files}")


def declare_with(root, entries, extra):
    (root / "contracts" / "order_summary.yaml").write_text(
        contract(entries) + extra, encoding="utf-8")


def test_an_exception_covers_exactly_one_entry(shop, monkeypatch):
    from datetime import date
    from truequery import declared as D
    monkeypatch.setattr(D, "today", lambda: date(2026, 12, 5))
    declare_with(shop, TWO, exception("reconciles_with:orders"))
    (shop / REL).write_text(PAID + "\n", encoding="utf-8")
    code, recs, doc = verify(shop, monkeypatch, PAID)
    assert code == 1                                 # main.orders: still open
    assert [r["status"] for r in recs] == ["excepted", "fail"]
    assert [e["declaration"] for e in doc["excepted"]] == [ID_ORDERS]
    code, out, _ = plain(shop, monkeypatch)
    assert (f"Excepted     {RC.RECONCILE} on {REL} ({ID_ORDERS}): exception in "
            "contracts/order_summary.yaml: Dana: the summary keeps paid orders, "
            "expires 2099-01-01 (more than a year ahead)") in out
    assert f"Found        1 warning ({RC.RECONCILE} on {REL} ({ID_MAIN})" in out
    # Only the excepted entry declared: exit 0 for it.
    declare_with(shop, SUPERSET, exception("reconciles_with:orders",
                                           expires="2027-01-31"))
    code, out, _ = plain(shop, monkeypatch)
    assert code == 0
    assert "Found        no result findings by the checks that ran" in out
    assert "expires 2027-01-31\n" in out


def test_an_expired_exception_leaves_the_entry_open(shop, monkeypatch):
    from datetime import date
    from truequery import declared as D
    monkeypatch.setattr(D, "today", lambda: date(2026, 12, 5))
    declare_with(shop, SUPERSET, exception("reconciles_with:orders",
                                           expires="2026-12-04"))
    code, recs, _ = verify(shop, monkeypatch, PAID)
    assert code == 1 and recs[0]["status"] == "fail"
    assert recs[0]["why"].endswith(
        "; the exception in contracts/order_summary.yaml expired on 2026-12-04")


def test_an_exception_for_a_sql_side_is_matched_by_its_path(shop, monkeypatch):
    (shop / "models" / "paid.sql").write_text(PAID + ";\n", encoding="utf-8")
    entry = "  - {against: ./models/paid.sql, relation: subset_of}\n"
    declare_with(shop, entry, exception("reconciles_with:models\\paid.sql",
                                        files="    files: [models/order_summary.sql]\n"))
    contracts, problems = P.load_contracts_reporting(str(shop))
    assert problems == []
    assert contracts["order_summary"]["reconciles_with"][0]["against"] == \
        "models/paid.sql"
    code, recs, doc = verify(shop, monkeypatch, ALL)
    assert recs[0]["status"] == "excepted" and code == 0
    assert recs[0]["metrics"]["declaration"] == \
        "contract:order_summary:reconciles_with:models/paid.sql"
    # files: scopes it: another file built from the contract isn't covered.
    (shop / "contracts" / "order_summary.yaml").write_text(
        contract(entry).replace("keys: [id]\n", "keys: [id]\nbuilt_by: "
                                "[models/order_summary.sql, models/b.sql]\n")
        + exception("reconciles_with:models/paid.sql",
                    files="    files: [models/order_summary.sql]\n"),
        encoding="utf-8")
    code, recs, _ = verify(shop, monkeypatch, ALL, name="models/b.sql")
    assert recs[0]["status"] == "fail" and code == 1


@pytest.mark.parametrize("extra, words", [
    (exception("reconciles_with:raw.orders"),
     "check 'reconciles_with:raw.orders' names no reconciles_with entry"),
    (exception("reconciles_with:../x.sql"), "unknown check"),
    ("", "is already compared in reconciles_with[0]"),
])
def test_exceptions_and_entries_that_cannot_name_one_comparison(
        shop, extra, words):
    entries = SUBSET + (SUBSET.replace("orders", "ORDERS") if not extra else "")
    declare_with(shop, entries, extra)
    _, problems = P.load_contracts_reporting(str(shop))
    assert any(words in p for p in problems), problems


@git
def test_an_uncommitted_exception_for_an_entry_says_so(shop, monkeypatch):
    declare(shop, SUPERSET)
    (shop / REL).write_text(PAID + "\n", encoding="utf-8")
    commit_all(shop)
    declare_with(shop, SUPERSET, exception("reconciles_with:orders",
                                           expires="2027-01-31"))
    code, out, _ = plain(shop, monkeypatch)
    assert code == 0
    assert ("expires 2027-01-31 (in an uncommitted change: confirm with the "
            "owner that they wrote it)") in out
    assert ("Changed      not committed: contracts/order_summary.yaml") in out


# -- built_by links the files that build the dataset --------------------------------
def test_built_by_runs_the_comparisons_on_the_files_it_lists(shop, monkeypatch):
    (shop / "contracts" / "order_summary.yaml").write_text(
        contract(SUPERSET).replace("keys: [id]\n", "keys: [id]\nbuilt_by: "
                                   "[models/paid_orders.sql]\n"),
        encoding="utf-8")
    code, recs, _ = verify(shop, monkeypatch, PAID, name="models/paid_orders.sql")
    (rec,) = recs
    assert rec["status"] == "fail" and code == 1
    assert rec["metrics"]["declaration"] == ID_ORDERS
    # The name link is replaced: the namesake file runs no comparison.
    code, recs, _ = verify(shop, monkeypatch, PAID)
    assert recs == []


def test_built_by_links_a_file_that_reads_its_namesake(shop, monkeypatch):
    """Declared, so linked even when it reads a table of the same name (a
    name link would skip it)."""
    import sqlite3
    con = sqlite3.connect(shop / "data" / "shop.sqlite")
    con.execute("CREATE TABLE order_summary AS SELECT id, amount FROM orders")
    con.commit()
    con.close()
    sql = "SELECT id, amount FROM order_summary"
    declare(shop, SUBSET)
    _, recs, _ = verify(shop, monkeypatch, sql)
    assert recs == []                                # by name: it reads it
    (shop / "contracts" / "order_summary.yaml").write_text(
        contract(SUBSET).replace("keys: [id]\n", "keys: [id]\nbuilt_by: "
                                 f"[{REL}]\n"), encoding="utf-8")
    _, recs, _ = verify(shop, monkeypatch, sql)
    assert [r["status"] for r in recs] == ["pass"]


def test_the_hook_follows_built_by(shop, monkeypatch):
    (shop / "contracts" / "order_summary.yaml").write_text(
        contract(SUPERSET).replace("keys: [id]\n", "keys: [id]\nbuilt_by: "
                                   "[models/paid_orders.sql]\n"),
        encoding="utf-8")
    (shop / "models" / "paid_orders.sql").write_text(PAID + "\n",
                                                     encoding="utf-8")
    out = hook(shop, "sqlite3 data/shop.sqlite < models/paid_orders.sql")
    assert f"[{RC.RECONCILE}] 2 keys (id) of orders are not in order_summary" \
        in out



# -- the citation, when the contract isn't committed --------------------------------
@git
def test_an_uncommitted_contract_citation_says_so(shop, monkeypatch):
    note = "; in an uncommitted change: confirm with the owner that they wrote it"
    (shop / REL).write_text(PAID + "\n", encoding="utf-8")
    declare(shop, SUPERSET)
    commit_all(shop)
    code, recs, _ = verify(shop, monkeypatch, PAID)
    assert recs[0]["why"].endswith(CITE)            # committed: no note
    declare(shop, SUPERSET + "  - {against: main.orders, relation: subset_of}\n")
    code, recs, _ = verify(shop, monkeypatch, PAID)
    assert recs[0]["status"] == "fail"
    assert recs[0]["why"].endswith(
        "(declared in contracts/order_summary.yaml reconciles_with by the "
        f"owner{note})")
    # Two passes cite the contract once, and the note once with it.
    declare(shop, SUBSET + "  - {against: main.orders, relation: subset_of}\n")
    _, out, _ = run_cli(["verify", "--query", REL], monkeypatch, shop)
    result = next(ln for ln in out.splitlines() if ln.startswith("Result  "))
    assert result.count("uncommitted change") == 1
    assert ("all as declared in contracts/order_summary.yaml reconciles_with "
            f"by the owner{note}") in result
    # The hook says it too, whole (no apostrophe in it to cut the message).
    declare(shop, SUPERSET.replace("}", ", keys: [id]}"))   # differs from HEAD
    out = hook(shop, RUN, {})
    assert f"by the owner{note})" in out
    declare(shop, SUPERSET)                                  # as committed
    out = hook(shop, RUN, {})
    assert out and "uncommitted" not in out
