"""Waivers split by who owns the truth.

- Findings from our own guesses (fan-out, empty, value-not-in-column,
  null-input, a grain given with --grain): `ignore add` hides them, as it
  always did, now worded "(ignored: <reason>, added with truequery ignore
  add)".
- Findings from a declaration (a metric, a contract's key): `ignore add
  --declaration <id>` only files a request; the finding stays open, counts
  and keeps the exit code. The owner's `exceptions:` in the contract or
  metric file (reason, expires) is the only waiver. `built_by:` declares
  which files build a dataset. The receipt names files under contracts/,
  metrics/ and .truequery/ignores.json changed during the session."""

from __future__ import annotations

import io
import json
from datetime import date

import pytest

from resultcheck_shop import by_rule, make_shop, run_cli
from test_result_metric import add_metrics
from truequery import contract_v2 as C2
from truequery import declared as D
from truequery import hook
from truequery import hookquery as HQ
from truequery import project as P
from truequery import resultcheck as RC

FANNED = ("SELECT o.id, o.amount, i.sku FROM orders o "
          "JOIN order_items i ON i.order_id = o.id")
GROSS = "SELECT SUM(amount) AS revenue FROM orders"   # the metric counts paid only
WIDE = ("version: 2\ndataset: orders_wide\ntable: orders_wide\nkeys: [id]\n"
        "grain: one row per order\ncolumns:\n  id: {type: integer}\n")
REVENUE = ("metric: revenue\nkind: simple\ndataset: orders\n"
           "measure: {agg: sum, column: amount, where: \"status = 'paid'\"}\n")


@pytest.fixture
def shop(tmp_path):
    # SQLite only (no DuckDB needed); the hook's checks are on by default
    # for a declared SQLite connection.
    root = add_metrics(make_shop(tmp_path / "p", default="lite", duck=False))
    (root / "contracts" / "orders_wide.yaml").write_text(WIDE, encoding="utf-8")
    (root / "models").mkdir()
    return root


def write(root, rel, sql):
    (root / rel).write_text(sql + "\n", encoding="utf-8")


def verify(root, monkeypatch, rel, *extra):
    return run_cli(["verify", "--query", rel, *extra], monkeypatch, root)


def verify_json(root, monkeypatch, rel, *extra):
    code, out, err = verify(root, monkeypatch, rel, "--json", *extra)
    return code, json.loads(out)


def ignore(root, monkeypatch, rule, target, *extra, reason="user: gross"):
    return run_cli(["ignore", "add", rule, target, "--reason", reason, *extra],
                   monkeypatch, root)


def ignores(root):
    return json.loads((root / ".truequery" / "ignores.json").read_text())["ignores"]


def session(root):
    return json.loads((root / ".truequery" / "session.json").read_text())


def set_metric(root, extra):
    (root / "metrics" / "revenue.yaml").write_text(REVENUE + extra,
                                                   encoding="utf-8")


# -- a request never hides a declared finding ------------------------------------
def test_agent_request_leaves_the_metric_failure_open(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 1
    code, out, err = ignore(shop, monkeypatch, RC.METRIC, "models/q.sql:1",
                            "--declaration", "metric:revenue")
    assert code == 0, err
    assert out.startswith("waiver requested with truequery ignore add: "
                          "result/metric-reconciles on models/q.sql:1 for "
                          "metric:revenue (reason recorded), not approved by "
                          "the owner: the finding stays open")
    assert "under `exceptions:` in metrics/revenue.yaml" in out
    (entry,) = ignores(shop)
    assert entry["declaration"] == "metric:revenue"
    assert entry["kind"] == "waiver_request"

    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 1                                  # exit code unchanged
    assert ("models/q.sql [result/metric-reconciles] the query gives "
            in out)
    assert ("(metric:revenue, linked: an output column has its name) "
            "(waiver requested with truequery ignore add, not approved by the owner)") in out
    assert ("Waiver       result/metric-reconciles on models/q.sql "
            "(metric:revenue): waiver requested with truequery ignore add, not approved by the owner: "
            "user: gross") in out
    found = [ln for ln in out.splitlines() if ln.startswith("Found")]
    assert found and found[0].startswith("Found        1 warning "
                                         "(result/metric-reconciles on "
                                         "models/q.sql: ")
    assert found[0].count("metric:revenue") == 1      # the id, said once
    assert "Ignored" not in out
    entry = session(shop)["result_checks"]["models/q.sql"]
    assert entry["open_findings"] == [RC.METRIC]
    assert entry["overridden"] == []
    assert entry["requested"] == [{"rule": RC.METRIC,
                                   "declaration": "metric:revenue"}]
    code, doc = verify_json(shop, monkeypatch, "models/q.sql")
    assert code == 1
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "fail"
    assert m["metrics"]["declaration"] == "metric:revenue"
    assert doc["waiver_requests"] == [{"rule": RC.METRIC,
                                       "declaration": "metric:revenue",
                                       "reason": "user: gross"}]


def test_agent_request_leaves_a_contract_key_failure_open(shop, monkeypatch):
    write(shop, "models/orders_wide.sql", FANNED)
    code, out, err = ignore(shop, monkeypatch, RC.GRAIN,
                            "models/orders_wide.sql:1", "--declaration",
                            "contract:orders_wide:key", reason="per item")
    assert code == 0, err
    assert "for contract:orders_wide:key" in out
    assert ("If models/orders_wide.sql doesn't build orders_wide, ask the "
            "user (the data's owner) to declare the files that do with "
            "`built_by:` in contracts/orders_wide.yaml; a waiver isn't the "
            "fix.") in out
    code, out, _ = verify(shop, monkeypatch, "models/orders_wide.sql")
    assert code == 1
    assert ("Waiver       result/duplicate-output-grain on "
            "models/orders_wide.sql (contract:orders_wide:key): waiver "
            "requested with truequery ignore add, not approved by the owner: "
            "per item") in out
    # The fix text sends a wrong link to built_by, not to an ignore.
    assert ("if this file does not build orders_wide, ask the user (the "
            "data's owner) to declare the files that do with `built_by:` in "
            "contracts/orders_wide.yaml (not an ignore)") in out
    # review's receipt shows the request with the open finding.
    code, out, _ = run_cli(["review", "models/orders_wide.sql"], monkeypatch,
                           shop)
    assert ("open: result/duplicate-output-grain; waiver requested with "
            "truequery ignore add, not approved by the owner: "
            "result/duplicate-output-grain "
            "(contract:orders_wide:key)") in out
    assert "1 open result finding" in out


def test_a_plain_ignore_never_touches_a_declared_finding(shop, monkeypatch):
    write(shop, "models/orders_wide.sql", FANNED)
    code, out, _ = ignore(shop, monkeypatch, RC.GRAIN,
                          "models/orders_wide.sql:1", reason="per item")
    assert code == 0
    assert "It covers a grain given with --grain only." in out
    code, out, _ = verify(shop, monkeypatch, "models/orders_wide.sql")
    assert code == 1
    assert "Ignored" not in out and "Waiver" not in out
    assert session(shop)["result_checks"]["models/orders_wide.sql"][
        "open_findings"] == [RC.GRAIN]


def test_a_hand_written_entry_without_a_declaration_hides_no_metric(
        shop, monkeypatch):
    """The CLI refuses a metric ignore without --declaration; one written
    by hand (or by an older version) still hides nothing."""
    write(shop, "models/q.sql", GROSS)
    ignore(shop, monkeypatch, RC.FANOUT, "models/q.sql:1")  # makes the file
    path = shop / ".truequery" / "ignores.json"
    data = json.loads(path.read_text())
    data["ignores"].append({**data["ignores"][0], "rule": RC.METRIC})
    data["ignores"].append({**data["ignores"][0], "rule": RC.METRIC,
                            "declaration": "metric:revenue",
                            "kind": "approved"})   # a hand-made "approval"
    path.write_text(json.dumps(data))
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 1
    assert "Ignored      result/metric-reconciles" not in out
    assert "waiver requested with truequery ignore add, not approved by the owner" in out


def test_declaration_is_required_for_a_metric(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    code, _, err = ignore(shop, monkeypatch, RC.METRIC, "models/q.sql:1")
    assert code == 2
    assert "an ignore can't silence it" in err
    assert "--declaration metric:<name>" in err
    assert "under `exceptions:` in the metric's file" in err
    assert not (shop / ".truequery" / "ignores.json").exists()


@pytest.mark.parametrize("rule, decl, words", [
    (RC.FANOUT, "metric:revenue", "come from TrueQuery's own checks"),
    (RC.METRIC, "contract:orders:key", "raises result/duplicate-output-grain"),
    (RC.METRIC, "metric:nope", "no metric named nope in metrics/"),
    (RC.GRAIN, "contract:nope:key", "no contract for dataset nope"),
    (RC.METRIC, "metric", "not a declaration id"),
    (RC.GRAIN, "contract:orders:grain", "not a declaration id"),
])
def test_bad_declarations_are_refused(shop, monkeypatch, rule, decl, words):
    write(shop, "models/q.sql", GROSS)
    code, _, err = ignore(shop, monkeypatch, rule, "models/q.sql:1",
                          "--declaration", decl)
    assert code == 2 and words in err, err


# -- our own guesses: ignores work as before, with the new wording ------------------
def test_own_guess_ignores_still_hide(shop, monkeypatch):
    sql = ("SELECT o.user_id, SUM(o.amount) AS total FROM orders o JOIN "
           "order_items i ON i.order_id = o.id GROUP BY o.user_id")
    write(shop, "models/q.sql", sql)
    assert verify(shop, monkeypatch, "models/q.sql")[0] == 1
    ignore(shop, monkeypatch, RC.FANOUT, "models/q.sql:1",
           reason="owner: per-item revenue")
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 0
    assert ("(ignored: owner: per-item revenue, added with truequery ignore "
            "add)") in out
    assert ("Ignored      result/join-fanout on models/q.sql (ignored: owner: "
            "per-item revenue, added with truequery ignore add; an override, "
            "not a pass)") in out


def test_value_not_in_column_ignore_still_hides(shop, monkeypatch):
    write(shop, "models/q.sql",
          "SELECT id, amount FROM orders WHERE status = 'Paid' OR amount > 4000")
    code, doc = verify_json(shop, monkeypatch, "models/q.sql")
    assert [c["status"] for c in by_rule(doc, RC.VALUE)] == ["fail"]
    ignore(shop, monkeypatch, RC.VALUE, "models/q.sql:1", reason="user: typo ok")
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 0
    assert ("Ignored      result/value-not-in-column on models/q.sql "
            "(ignored: user: typo ok, added with truequery ignore add; an "
            "override, not a pass)") in out


def test_a_grain_from_the_flag_is_our_own_guess(shop, monkeypatch):
    write(shop, "models/q.sql", FANNED)
    code, doc = verify_json(shop, monkeypatch, "models/q.sql", "--grain", "id")
    (g,) = by_rule(doc, RC.GRAIN)
    assert g["status"] == "fail" and "declaration" not in g["metrics"]
    ignore(shop, monkeypatch, RC.GRAIN, "models/q.sql:1", reason="user: rows")
    code, out, _ = verify(shop, monkeypatch, "models/q.sql", "--grain", "id")
    assert code == 0
    assert "Ignored      result/duplicate-output-grain on models/q.sql" in out


def test_dataset_flag_grain_is_declared(shop, monkeypatch):
    write(shop, "models/q.sql", FANNED)
    code, doc = verify_json(shop, monkeypatch, "models/q.sql", "--dataset",
                            "orders_wide")
    (g,) = by_rule(doc, RC.GRAIN)
    assert g["status"] == "fail"
    assert g["metrics"]["declaration"] == "contract:orders_wide:key"
    ignore(shop, monkeypatch, RC.GRAIN, "models/q.sql:1", reason="x")
    code, _, _ = verify(shop, monkeypatch, "models/q.sql", "--dataset",
                        "orders_wide")
    assert code == 1


def test_allow_result_cannot_silence_a_declared_finding(shop, monkeypatch):
    code, out, err = run_cli(["verify", "--sql", GROSS, "--allow-result",
                              RC.METRIC], monkeypatch, shop)
    assert code == 1
    assert ("Not ignored  result/metric-reconciles on ad-hoc (metric:revenue): "
            "--allow-result doesn't cover a finding from a declaration") in out
    # Said once, in the receipt.
    assert out.count("--allow-result") == 1 and "--allow-result" not in err


# -- the owner's exceptions -------------------------------------------------------
def test_an_exception_that_applies_is_excepted(shop, monkeypatch):
    set_metric(shop, "exceptions:\n  - reason: \"Dana (finance): gross for "
                     "the board pack\"\n    expires: 2099-01-31\n")
    write(shop, "models/q.sql", GROSS)
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 0
    assert ("Excepted     result/metric-reconciles on models/q.sql "
            "(metric:revenue): exception in metrics/revenue.yaml: Dana "
            "(finance): gross for the board pack, expires 2099-01-31") in out
    assert "[result/metric-reconciles]" not in out
    code, doc = verify_json(shop, monkeypatch, "models/q.sql")
    (m,) = by_rule(doc, RC.METRIC)
    assert m["status"] == "excepted"
    assert m["metrics"]["exception"] == {"source": "metrics/revenue.yaml",
                                         "expires": "2099-01-31",
                                         "uncommitted": False}
    entry = session(shop)["result_checks"]["models/q.sql"]
    assert entry["open_findings"] == []
    assert entry["excepted"] == [{"rule": RC.METRIC,
                                  "declaration": "metric:revenue",
                                  "source": "metrics/revenue.yaml",
                                  "expires": "2099-01-31",
                                  "uncommitted": False}]
    code, out, _ = run_cli(["review", "models/q.sql"], monkeypatch, shop)
    assert ("excepted: result/metric-reconciles (metric:revenue; "
            "exception in metrics/revenue.yaml, expires 2099-01-31)") in out
    assert "by the owner" not in out


def test_an_expired_exception_leaves_it_open(shop, monkeypatch):
    set_metric(shop, "exceptions:\n  - reason: board pack\n"
                     "    expires: 2026-12-31\n")
    write(shop, "models/q.sql", GROSS)
    monkeypatch.setattr(D, "today", lambda: date(2026, 12, 31))
    assert verify(shop, monkeypatch, "models/q.sql")[0] == 0  # the last day
    monkeypatch.setattr(D, "today", lambda: date(2027, 1, 1))
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 1
    assert ("; the exception in metrics/revenue.yaml expired on 2026-12-31"
            in out)
    assert "Excepted" not in out


def test_exception_files_scope_it(shop, monkeypatch):
    set_metric(shop, "exceptions:\n  - files: [models/board.sql]\n"
                     "    reason: board pack\n    expires: 2099-01-01\n")
    write(shop, "models/q.sql", GROSS)
    write(shop, "models/board.sql", GROSS)
    assert verify(shop, monkeypatch, "models/q.sql")[0] == 1
    assert verify(shop, monkeypatch, "models/board.sql")[0] == 0
    # An inline query is no file: a files-scoped exception doesn't cover it.
    code, _, _ = run_cli(["verify", "--sql", GROSS], monkeypatch, shop)
    assert code == 1


def test_a_contract_key_exception(shop, monkeypatch):
    (shop / "contracts" / "orders_wide.yaml").write_text(
        WIDE + "exceptions:\n  - check: key\n    reason: one row per item "
               "until the rebuild\n    expires: 2099-06-30\n",
        encoding="utf-8")
    write(shop, "models/orders_wide.sql", FANNED)
    code, out, _ = verify(shop, monkeypatch, "models/orders_wide.sql")
    assert code == 0
    assert ("Excepted     result/duplicate-output-grain on "
            "models/orders_wide.sql (contract:orders_wide:key): exception in "
            "contracts/orders_wide.yaml: one row per item until the rebuild, "
            "expires 2099-06-30") in out


def test_an_exception_never_covers_our_own_guesses(shop, monkeypatch):
    set_metric(shop, "exceptions:\n  - reason: x\n    expires: 2099-01-01\n")
    sql = ("SELECT SUM(o.amount) AS revenue FROM orders o JOIN order_items i "
           "ON i.order_id = o.id WHERE o.status = 'paid'")
    write(shop, "models/q.sql", sql)
    code, doc = verify_json(shop, monkeypatch, "models/q.sql")
    assert code == 1
    assert [c["status"] for c in by_rule(doc, RC.FANOUT)] == ["fail"]


# -- validation -------------------------------------------------------------------
BASE = {"version": 2, "dataset": "orders", "grain": "one row per order",
        "keys": ["id"]}


@pytest.mark.parametrize("extra, words", [
    ({"exceptions": [{"check": "key", "expires": "2099-01-01"}]},
     "reason is required"),
    ({"exceptions": [{"check": "key", "reason": "  ", "expires": "2099-01-01"}]},
     "reason is required"),
    ({"exceptions": [{"check": "key", "reason": "x"}]}, "expires is required"),
    ({"exceptions": [{"check": "key", "reason": "x", "expires": "2099-13-01"}]},
     "is not a real date"),
    ({"exceptions": [{"check": "key", "reason": "x", "expires": "soon"}]},
     "must be a date (YYYY-MM-DD)"),
    ({"exceptions": [{"reason": "x", "expires": "2099-01-01"}]},
     "check is required"),
    ({"exceptions": [{"check": "grain", "reason": "x",
                      "expires": "2099-01-01"}]}, "unknown check 'grain'"),
    ({"exceptions": [{"check": "key", "reason": "x", "expires": "2099-01-01",
                      "approved_by": "me"}]}, "unknown keys ['approved_by']"),
    ({"exceptions": [{"check": "key", "reason": "x", "expires": "2099-01-01",
                      "files": "models/a.sql"}]}, "files must be a non-empty"),
    ({"exceptions": [{"check": "key", "reason": "x", "expires": "2099-01-01",
                      "files": ["../a.sql"]}]}, "must be a path relative"),
    ({"exceptions": {"check": "key"}}, "exceptions must be a list"),
    ({"built_by": "models/a.sql"}, "built_by must be a list"),
    ({"built_by": ["models/a.py"]}, "must be a .sql file"),
    ({"built_by": ["../outside.sql"]}, "inside it"),
    ({"built_by": ["/abs/a.sql"]}, "inside it"),
    ({"built_by": ["models/*.sql"]}, "no wildcards"),
])
def test_contract_validation_errors(extra, words):
    with pytest.raises(ValueError) as exc:
        C2.validate_contract_v2({**BASE, **extra}, "contracts/orders.yaml")
    assert words in str(exc.value)


def test_a_datetime_expiry_is_refused():
    from datetime import datetime
    with pytest.raises(ValueError, match="without a time"):
        C2.validate_contract_v2({**BASE, "exceptions": [{
            "check": "key", "reason": "x",
            "expires": datetime(2099, 1, 1, 10, 0)}]}, "c.yaml")


def test_valid_exceptions_and_built_by_are_normalised():
    out = C2.validate_contract_v2({**BASE, "built_by": ["./models\\a.sql"],
                                   "reconciles_with": [{
                                       "against": "raw.orders",
                                       "relation": "subset_of"}],
                                   "exceptions": [{
                                       "check": "reconciles_with:raw.orders",
                                       "reason": " r ",
                                       "expires": date(2099, 1, 1),
                                       "files": ["./models/a.sql"]}]},
                                  "c.yaml")
    assert out["built_by"] == ["models/a.sql"]
    assert out["exceptions"] == [{"reason": "r", "expires": "2099-01-01",
                                  "check": "reconciles_with:raw.orders",
                                  "files": ["models/a.sql"]}]
    assert C2.validate_contract_v2({**BASE, "built_by": []}, "c.yaml")[
        "built_by"] == []


def test_metric_exceptions_take_no_check():
    raw = {"metric": "revenue", "kind": "simple", "dataset": "orders",
           "measure": {"agg": "sum", "column": "amount"}}
    with pytest.raises(ValueError, match="takes no check"):
        C2.validate_metric({**raw, "exceptions": [{
            "check": "key", "reason": "x", "expires": "2099-01-01"}]}, "m.yaml")
    with pytest.raises(ValueError, match="expires is required"):
        C2.validate_metric({**raw, "exceptions": [{"reason": "x"}]}, "m.yaml")


def test_json_schemas_know_the_new_fields():
    import os
    import jsonschema
    here = os.path.dirname(C2.__file__)
    with open(os.path.join(here, "schemas", "contract-v2.schema.json")) as h:
        cs = jsonschema.Draft202012Validator(json.load(h))
    with open(os.path.join(here, "schemas", "metric-v1.schema.json")) as h:
        ms = jsonschema.Draft202012Validator(json.load(h))
    good = {**BASE, "built_by": ["models/a.sql"], "exceptions": [
        {"check": "key", "reason": "x", "expires": "2099-01-01",
         "files": ["models/a.sql"]}]}
    assert not list(cs.iter_errors(good))
    assert list(cs.iter_errors({**BASE, "exceptions": [{"check": "key",
                                                        "reason": "x"}]}))
    assert list(cs.iter_errors({**BASE, "built_by": ["models/a.py"]}))
    metric = {"metric": "revenue", "kind": "simple", "dataset": "orders",
              "measure": {"agg": "sum", "column": "amount"},
              "exceptions": [{"reason": "x", "expires": "2099-01-01"}]}
    assert not list(ms.iter_errors(metric))
    assert list(ms.iter_errors({**metric, "exceptions": [{"reason": "x"}]}))


def test_a_broken_exception_makes_the_contract_invalid(shop, monkeypatch):
    (shop / "contracts" / "orders_wide.yaml").write_text(
        WIDE + "exceptions:\n  - check: key\n    reason: x\n", encoding="utf-8")
    code, out, _ = run_cli(["contract", "validate"], monkeypatch, shop)
    assert code != 0 and "expires is required" in out + _


# -- built_by: declaring the link ---------------------------------------------------
def with_built_by(root, listed):
    (root / "contracts" / "orders_wide.yaml").write_text(
        WIDE + f"built_by: {json.dumps(listed)}\n", encoding="utf-8")


def grain_of(root, monkeypatch, rel, sql):
    write(root, rel, sql)
    _, doc = verify_json(root, monkeypatch, rel)
    (g,) = by_rule(doc, RC.GRAIN)
    return g


def test_built_by_replaces_the_name_link(shop, monkeypatch):
    with_built_by(shop, ["models/build_wide.sql"])
    g = grain_of(shop, monkeypatch, "models/orders_wide.sql", FANNED)
    assert g["status"] == "not_applicable"
    assert g["why"] == ("built_by in the orders_wide contract does not list "
                        "this file, so no grain was checked against its key")
    g = grain_of(shop, monkeypatch, "models/build_wide.sql", FANNED)
    assert g["status"] == "fail"
    assert g["why"].endswith("(grain from the orders_wide contract, "
                             "contract:orders_wide:key: its built_by lists "
                             "this file)")
    assert g["metrics"]["declaration"] == "contract:orders_wide:key"
    assert "built_by" not in g["fix"]   # declared: no hint to declare it


def test_built_by_empty_links_no_file(shop, monkeypatch):
    with_built_by(shop, [])
    g = grain_of(shop, monkeypatch, "models/orders_wide.sql", FANNED)
    assert g["status"] == "not_applicable"


def test_a_built_by_file_reading_its_namesake_is_linked(shop, monkeypatch):
    (shop / "contracts" / "orders.yaml").write_text(
        (shop / "contracts" / "orders.yaml").read_text()
        + "built_by: [models/orders.sql]\n", encoding="utf-8")
    g = grain_of(shop, monkeypatch, "models/orders.sql", FANNED)
    assert g["status"] == "fail"
    assert g["metrics"]["declaration"] == "contract:orders:key"


def test_a_built_by_file_without_the_key_is_not_verified(shop, monkeypatch):
    with_built_by(shop, ["models/build_wide.sql"])
    g = grain_of(shop, monkeypatch, "models/build_wide.sql",
                 "SELECT user_id, SUM(amount) AS total FROM orders "
                 "GROUP BY user_id")
    assert g["status"] == "not_verified"
    assert g["why"].startswith("the result has no column id")


def test_draft_contracts_built_by_links_nothing(shop, monkeypatch):
    (shop / "contracts" / "orders_wide.yaml").write_text(
        WIDE + "built_by: [models/build_wide.sql]\nstatus: draft\n"
               "inferred_from: a sample\n", encoding="utf-8")
    g = grain_of(shop, monkeypatch, "models/build_wide.sql", FANNED)
    assert g["status"] == "not_applicable"


# -- the hook honours the same rules --------------------------------------------------
def hook_run(root, command, session=None):
    cfg = P.load_config(str(root)) or {}
    return HQ.post_tool_use(str(root), cfg, {} if session is None else session,
                            command, str(root))


def test_hook_says_a_request_and_keeps_the_finding_open(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    ignore(shop, monkeypatch, RC.METRIC, "models/q.sql:1", "--declaration",
           "metric:revenue")
    sess: dict = {}
    out = hook_run(shop, "sqlite3 data/shop.sqlite < models/q.sql", sess)
    assert out and "[TrueQuery] models/q.sql [result/metric-reconciles]" in out
    assert ("(metric:revenue, linked: an output column has its name) "
            "(waiver requested with truequery ignore add, not approved by the owner)") in out
    entry = sess["result_checks"]["models/q.sql"]
    assert entry["open_findings"] == [RC.METRIC]
    assert entry["requested"] == [{"rule": RC.METRIC,
                                   "declaration": "metric:revenue"}]


def test_hook_honours_an_exception(shop):
    set_metric(shop, "exceptions:\n  - reason: x\n    expires: 2099-01-01\n")
    write(shop, "models/q.sql", GROSS)
    sess: dict = {}
    out = hook_run(shop, "sqlite3 data/shop.sqlite < models/q.sql", sess)
    assert not out or "metric-reconciles" not in out
    assert sess["result_checks"]["models/q.sql"]["excepted"][0][
        "source"] == "metrics/revenue.yaml"
    # Inline: no file, so an exception without files covers it too.
    out = hook_run(shop, f'sqlite3 data/shop.sqlite "{GROSS}"')
    assert not out or "metric-reconciles" not in out


def test_hook_honours_built_by(shop):
    with_built_by(shop, ["models/build_wide.sql"])
    write(shop, "models/orders_wide.sql", FANNED)
    write(shop, "models/build_wide.sql", FANNED)
    out = hook_run(shop, "sqlite3 data/shop.sqlite < models/orders_wide.sql")
    assert not out or "duplicate-output-grain" not in out
    out = hook_run(shop, "sqlite3 data/shop.sqlite < models/build_wide.sql")
    assert out and ("models/build_wide.sql [result/duplicate-output-grain]"
                    in out)
    assert "contract:orders_wide:key: its built_by lists this file" in out


def test_hook_plain_ignore_on_a_declared_grain_hides_nothing(shop, monkeypatch):
    write(shop, "models/orders_wide.sql", FANNED)
    ignore(shop, monkeypatch, RC.GRAIN, "models/orders_wide.sql:1")
    out = hook_run(shop, "sqlite3 data/shop.sqlite < models/orders_wide.sql")
    assert out and "[result/duplicate-output-grain]" in out
    # Whole: the apostrophes in the why and the fix aren't read as one
    # long quoted literal and cut.
    assert ("(grain from the orders_wide contract, contract:orders_wide:key: "
            "the file is named after it) (fix: ") in out
    assert "contracts/orders_wide.yaml (not an ignore))" in out


# -- evidence stays value-free -------------------------------------------------------
def test_evidence_holds_ids_not_values(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    ignore(shop, monkeypatch, RC.METRIC, "models/q.sql:1", "--declaration",
           "metric:revenue", reason="secret-reason-text")
    verify(shop, monkeypatch, "models/q.sql")
    set_metric(shop, "exceptions:\n  - reason: owner-reason-text\n"
                     "    expires: 2099-01-01\n")
    verify(shop, monkeypatch, "models/q.sql")
    lines = (shop / ".truequery" / "evidence.jsonl").read_text().splitlines()
    first, second = (json.loads(ln) for ln in lines[-2:])
    assert first["waiver_requests"] == [{"rule": RC.METRIC,
                                         "declaration": "metric:revenue"}]
    assert second["excepted"] == [{"rule": RC.METRIC,
                                   "declaration": "metric:revenue",
                                   "source": "metrics/revenue.yaml",
                                   "expires": "2099-01-01"}]
    text = "\n".join(lines[-2:])
    from resultcheck_shop import S
    gross = sum(o[2] for o in S.ORDERS)
    paid = sum(o[2] for o in S.ORDERS if o[3] == "paid")
    for value in (str(gross), str(paid), f"{gross:,}", f"{paid:,}",
                  "secret-reason-text", "owner-reason-text"):
        assert value not in text


# -- what changed during the session -------------------------------------------------
class Args:
    def __init__(self, harness="claude"):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, "project")


def hook_event(root, monkeypatch, payload):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin",
                        lambda timeout=5.0: json.dumps(payload))
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(Args())
    return out.getvalue()


def edit_event(root, monkeypatch, rel):
    return hook_event(root, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(root / rel)}})


CHANGED = ("Changed      during the last agent session: "
           ".truequery/ignores.json (new), contracts/orders.yaml, "
           "metrics/paid_share.yaml (deleted) (declarations and waivers: "
           "confirm with the owner)")


def test_receipt_flags_changes_after_the_first_hook_event(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    edit_event(shop, monkeypatch, "models/q.sql")       # the baseline
    assert isinstance(session(shop)["declared_base"], dict)
    contract = shop / "contracts" / "orders.yaml"
    contract.write_text(contract.read_text() + "# edited\n", encoding="utf-8")
    (shop / "metrics" / "paid_share.yaml").unlink()
    ignore(shop, monkeypatch, RC.METRIC, "models/q.sql:1", "--declaration",
           "metric:revenue")
    edit_event(shop, monkeypatch, "models/q.sql")       # never overwritten
    _, out, _ = run_cli(["review", "models/q.sql"], monkeypatch, shop)
    assert CHANGED in out
    assert "Contracts changed in the last agent session" not in out
    _, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert CHANGED in out


def test_an_edit_at_the_first_event_counts(shop, monkeypatch):
    contract = shop / "contracts" / "orders_wide.yaml"
    contract.write_text(WIDE + "# edited\n", encoding="utf-8")
    edit_event(shop, monkeypatch, "contracts/orders_wide.yaml")
    _, out, _ = run_cli(["review", "contracts"], monkeypatch, shop)
    assert ("Changed      during the last agent session: "
            "contracts/orders_wide.yaml (declarations") in out


def test_an_edit_of_ignores_json_wakes_the_hook(shop, monkeypatch):
    (shop / ".truequery").mkdir(exist_ok=True)
    (shop / ".truequery" / "ignores.json").write_text('{"ignores": []}')
    edit_event(shop, monkeypatch, ".truequery/ignores.json")
    assert session(shop)["declared_edits"] == [".truequery/ignores.json"]


def test_no_baseline_no_line(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    ignore(shop, monkeypatch, RC.FANOUT, "models/q.sql:1")
    _, out, _ = run_cli(["review", "models/q.sql"], monkeypatch, shop)
    assert "Changed " not in out
    _, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert "Changed " not in out
    assert session(shop)["declared_base"] is None


def test_a_new_session_takes_a_new_baseline(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    edit_event(shop, monkeypatch, "models/q.sql")
    ignore(shop, monkeypatch, RC.FANOUT, "models/q.sql:1")
    hook_event(shop, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(shop / "models/q.sql")},
        "session_id": "s2"})
    _, out, _ = run_cli(["review", "models/q.sql"], monkeypatch, shop)
    assert "Changed " not in out


# -- nothing changes where nothing is declared -----------------------------------------
def test_no_declarations_no_new_output(tmp_path, monkeypatch):
    root = make_shop(tmp_path / "bare", default="lite", duck=False)
    (root / "models").mkdir()
    write(root, "models/q.sql", FANNED)
    edit_event(root, monkeypatch, "models/q.sql")
    code, out, _ = verify(root, monkeypatch, "models/q.sql")
    for word in ("Changed ", "Waiver ", "Excepted ", "Not ignored",
                 "declaration", "built_by"):
        assert word not in out
    code, doc = verify_json(root, monkeypatch, "models/q.sql")
    assert "waiver_requests" not in doc and "excepted" not in doc
    for c in doc["result_checks"]:
        assert "declaration" not in c["metrics"]
    entry = session(root)["result_checks"]["models/q.sql"]
    assert "requested" not in entry and "excepted" not in entry
    out = hook_run(root, "sqlite3 data/shop.sqlite < models/q.sql")
    assert out is None or "declar" not in out
    _, out, _ = run_cli(["review", "models/q.sql"], monkeypatch, root)
    assert "Changed " not in out
    record = json.loads((root / ".truequery" / "evidence.jsonl").read_text()
                        .splitlines()[-1])
    assert "waiver_requests" not in record and "excepted" not in record


def test_parse_id_shapes():
    assert D.parse_id("metric:net_revenue").rule == RC.METRIC
    d = D.parse_id("contract:shop.orders:key")
    assert (d.name, d.check, d.rule) == ("shop.orders", "key", RC.GRAIN)
    d = D.parse_id("contract:orders_daily:reconciles_with:raw.orders")
    assert (d.name, d.check, d.rule) == ("orders_daily",
                                         "reconciles_with:raw.orders",
                                         RC.RECONCILE)
    assert D.reconciles_id("a", "b") == "contract:a:reconciles_with:b"
    for bad in ("", "metric:", "metric:a b;", "contract:x", "contract::key",
                "other:x"):
        with pytest.raises(ValueError):
            D.parse_id(bad)


# -- review fixes: flags add checks, never replace a declared one ------------------
def test_grain_flag_keeps_the_declared_grain(shop, monkeypatch):
    write(shop, "models/orders_wide.sql", FANNED)
    code, doc = verify_json(shop, monkeypatch, "models/orders_wide.sql",
                            "--grain", "id,sku")
    assert code == 1
    declared, flag = by_rule(doc, RC.GRAIN)
    assert declared["status"] == "fail"
    assert declared["metrics"]["declaration"] == "contract:orders_wide:key"
    assert flag["status"] == "pass" and "declaration" not in flag["metrics"]
    # An ignore on the flag's own guess never hides the declared one.
    ignore(shop, monkeypatch, RC.GRAIN, "models/orders_wide.sql:1")
    code, _, _ = verify(shop, monkeypatch, "models/orders_wide.sql",
                        "--grain", "id,sku")
    assert code == 1


def test_dataset_flag_adds_its_key_beside_the_file_link(shop, monkeypatch):
    write(shop, "models/orders_wide.sql", FANNED)
    code, doc = verify_json(shop, monkeypatch, "models/orders_wide.sql",
                            "--dataset", "orders")
    assert code == 1
    ids = sorted(g["metrics"].get("declaration", "") for g in
                 by_rule(doc, RC.GRAIN))
    assert ids == ["contract:orders:key", "contract:orders_wide:key"]


def test_metric_flag_keeps_the_linked_metric(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    code, doc = verify_json(shop, monkeypatch, "models/q.sql", "--metric",
                            "revenue_by_user")
    assert code == 1
    by_name = {m["metrics"]["metric"]: m for m in by_rule(doc, RC.METRIC)}
    assert by_name["revenue"]["status"] == "fail"
    assert by_name["revenue"]["metrics"]["declaration"] == "metric:revenue"
    assert by_name["revenue_by_user"]["status"] == "not_applicable"


def test_mcp_flags_add_checks(shop):
    from truequery import mcp_server
    write(shop, "models/orders_wide.sql", FANNED)
    write(shop, "models/q.sql", GROSS)

    def call(arguments):
        srv = mcp_server.MCPServer(root=str(shop))
        srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-11-25",
                                       "capabilities": {},
                                       "clientInfo": {"name": "t",
                                                      "version": "0"}}})
        resp = srv.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "truequery_verify_query",
                       "arguments": arguments}})
        return resp["result"]["content"][0]["text"]
    text = call({"path": "models/orders_wide.sql", "grain": "id,sku"})
    assert text.startswith("findings reported")
    assert "contract:orders_wide:key" in text
    text = call({"path": "models/q.sql", "metric": "revenue_by_user"})
    assert text.startswith("findings reported")
    assert "[result/metric-reconciles] the query gives" in text


def test_mcp_names_the_contract_file_a_declaration_came_from(shop):
    """Over MCP the loader is jailed to the root: the file a contract's
    key or exception comes from is still named, not a bare contracts/."""
    from truequery import mcp_server
    write(shop, "models/orders_wide.sql", FANNED)
    (shop / "contracts" / "orders_wide.yaml").write_text(
        WIDE + "exceptions:\n  - check: key\n    reason: \"Dana: one row per "
        "item\"\n    expires: 2099-01-01\n", encoding="utf-8")
    srv = mcp_server.MCPServer(root=str(shop))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_verify_query",
                   "arguments": {"path": "models/orders_wide.sql"}}})
    text = resp["result"]["content"][0]["text"]
    assert ("exception in contracts/orders_wide.yaml: Dana: one row per item"
            in text), text
    assert "exception in contracts/:" not in text


def test_hook_compares_every_metric_named_column(shop):
    write(shop, "models/q.sql", "SELECT SUM(amount) AS revenue, "
                                "COUNT(*) AS paid_share FROM orders")
    sess: dict = {}
    out = hook_run(shop, "sqlite3 data/shop.sqlite < models/q.sql", sess)
    assert out and "metric:revenue" in out and "metric:paid_share" in out


# -- review fixes: deleted, broken and uncommitted declarations ---------------------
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


@git
def test_a_deleted_metric_is_named_without_a_hook(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    commit_all(shop)
    (shop / "metrics" / "revenue.yaml").unlink()     # before any hook event
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert ("Changed      not committed: metrics/revenue.yaml (deleted) "
            "(declarations and waivers: confirm with the owner)") in out
    code, out, _ = run_cli(["review", "models/q.sql"], monkeypatch, shop)
    assert "metrics/revenue.yaml (deleted)" in out
    assert "Changed" in out


@git
def test_stop_names_a_deleted_metric(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    commit_all(shop)
    (shop / "metrics" / "revenue.yaml").unlink()
    hook_event(shop, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "sqlite3 data/shop.sqlite < models/q.sql"}})
    out = hook_event(shop, monkeypatch, {"hook_event_name": "Stop",
                                         "stop_hook_active": False})
    assert ("[TrueQuery] declarations and waivers changed (not committed: "
            "metrics/revenue.yaml (deleted)): tell the user") in out


@git
def test_an_uncommitted_exception_says_so(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    commit_all(shop)
    set_metric(shop, "exceptions:\n  - reason: gross\n    expires: 2027-01-01\n")
    monkeypatch.setattr(D, "today", lambda: date(2026, 12, 5))
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 0                    # it still applies: the owner decides
    assert ("Excepted     result/metric-reconciles on models/q.sql "
            "(metric:revenue): exception in metrics/revenue.yaml: gross, "
            "expires 2027-01-01 (in an uncommitted change: confirm with the "
            "owner that they wrote it)") in out
    assert "by the owner" not in out
    commit_all(shop)                    # committed: no note
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert "expires 2027-01-01\n" in out and "uncommitted" not in out


def test_no_git_no_changed_line(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    monkeypatch.setattr(hook, "_git", lambda *a, **k: None)
    (shop / "metrics" / "revenue.yaml").unlink()
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert "Changed" not in out


def test_an_invalid_metric_is_said_where_it_would_run(shop, monkeypatch):
    write(shop, "models/q.sql", GROSS)
    set_metric(shop, "bogus: 1\n")
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert ("Not checked  metrics/revenue.yaml is not valid (unknown keys "
            "['bogus']): its checks didn't run") in out
    sess: dict = {}
    first = hook_run(shop, "sqlite3 data/shop.sqlite < models/q.sql", sess)
    assert first and ("[TrueQuery] metrics/revenue.yaml is not valid "
                      "(unknown keys ['bogus']): its checks didn't run. "
                      "Tell the user.") in first
    write(shop, "models/q.sql", GROSS + " WHERE 1 = 1")
    again = hook_run(shop, "sqlite3 data/shop.sqlite < models/q.sql", sess)
    assert not again or "is not valid" not in again     # once per session


def test_an_invalid_contract_named_after_the_file_says_why(shop, monkeypatch):
    write(shop, "models/orders_wide.sql", FANNED)
    (shop / "contracts" / "orders_wide.yaml").write_text(WIDE + "bogus: 1\n",
                                                         encoding="utf-8")
    code, doc = verify_json(shop, monkeypatch, "models/orders_wide.sql")
    (g,) = by_rule(doc, RC.GRAIN)
    assert g["status"] == "not_applicable"
    assert g["why"].startswith("contracts/orders_wide.yaml, which this file "
                               "is named after, is not valid (")
    assert "no grain was given" not in g["why"]
    code, out, _ = verify(shop, monkeypatch, "models/orders_wide.sql")
    assert out.count("contracts/orders_wide.yaml") == 1   # said once


def test_a_draft_contract_named_after_the_file_says_why(shop, monkeypatch):
    write(shop, "models/orders_wide.sql", FANNED)
    (shop / "contracts" / "orders_wide.yaml").write_text(
        WIDE + "status: draft\ninferred_from: data/orders.csv\n",
        encoding="utf-8")
    _, doc = verify_json(shop, monkeypatch, "models/orders_wide.sql")
    (g,) = by_rule(doc, RC.GRAIN)
    assert g["why"].startswith("the orders_wide contract is a draft")


# -- review fixes: validation ----------------------------------------------------
@pytest.mark.parametrize("pattern", ["models/*.sql", "models/q?.sql",
                                     "models/[a].sql"])
def test_exception_files_take_no_wildcards(shop, pattern):
    set_metric(shop, "exceptions:\n  - reason: x\n    expires: 2027-01-01\n"
                     f"    files: [\"{pattern}\"]\n")
    _, problems = P.load_metrics_reporting(str(shop))
    assert any("no wildcards" in p for p in problems)


def test_far_expiry_is_a_warning(shop, monkeypatch):
    set_metric(shop, "exceptions:\n  - reason: x\n    expires: 2099-01-01\n")
    monkeypatch.setattr(D, "today", lambda: date(2026, 12, 5))
    code, out, _ = run_cli(["contract", "validate"], monkeypatch, shop)
    assert code == 0
    assert ("metrics/revenue.yaml: [warning] metric: exceptions[0] expires on "
            "2099-01-01, more than a year ahead: an exception should end "
            "soon") in out
    set_metric(shop, "exceptions:\n  - reason: x\n    expires: 2027-06-01\n")
    code, out, _ = run_cli(["contract", "validate"], monkeypatch, shop)
    assert "[warning]" not in out


def test_stop_says_a_requested_waiver_is_not_approved(shop, monkeypatch):
    """Stop names the open finding the agent asked to waive, with the
    request's wording, and leaves it to the owner."""
    write(shop, "models/q.sql", GROSS)
    code, _, err = ignore(shop, monkeypatch, RC.METRIC, "models/q.sql:1",
                          "--declaration", "metric:revenue")
    assert code == 0, err
    edit_event(shop, monkeypatch, "models/q.sql")    # the agent wrote it
    out = hook_event(shop, monkeypatch, {"hook_event_name": "Stop",
                                         "stop_hook_active": False})
    assert "[TrueQuery] open result finding on models/q.sql" in out
    assert ("[TrueQuery] waiver requested with truequery ignore add, not "
            "approved by the owner: result/metric-reconciles (metric:revenue) "
            "on models/q.sql stays open. Tell the user; only the owner can "
            "waive it, with an exception (reason, expires) in the contract or "
            "metric file.") in out


def test_asking_twice_keeps_one_request_with_the_newer_reason(shop,
                                                              monkeypatch):
    write(shop, "models/q.sql", GROSS)
    for reason in ("user: gross", "user: gross, for the board pack"):
        code, _, err = ignore(shop, monkeypatch, RC.METRIC, "models/q.sql:1",
                              "--declaration", "metric:revenue", reason=reason)
        assert code == 0, err
    requests = [e for e in ignores(shop) if e.get("declaration")]
    assert len(requests) == 1
    assert requests[0]["reason"] == "user: gross, for the board pack"
    code, out, _ = verify(shop, monkeypatch, "models/q.sql")
    assert code == 1
    assert out.count("Waiver       result/metric-reconciles") == 1
