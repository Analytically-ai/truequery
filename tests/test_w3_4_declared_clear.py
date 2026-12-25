"""W3-4 amendment 1 (owner, 2026-12-24): a key a contract or a dbt test
declares may raise a finding as declared, but may clear one only after a
live uniqueness check on the data, inside the result checks' budget. The
database's own key needs no check. Clearing verdicts: an AVG within the
key, a COUNT(*) over a LEFT JOIN on it, a COUNT that counts the joined
rows (grouped by the key, or one row picked). A key that doesn't hold
leaves the finding standing and says so; a check that can't run is a
warning that the key wasn't re-confirmed, never a pass, not a finding."""

from __future__ import annotations

import time

import pytest

from truequery import adapters, hookquery, keylookup
from truequery import project as P
from truequery import resultcheck as RC

from test_w3_4_measured_keys import (AVG_PER_ACCOUNT, COUNT_STAR, change,
                                     colour_project, fanout, project, verify)

CONTRACT = ("version: 2\ndataset: accounts\ntable: accounts\n"
            "grain: one row per account\nkeys: [account_id]\n")
GROUPED = ("SELECT a.account_id, COUNT(a.account_id) AS orders\n"
           "FROM accounts a JOIN orders o ON o.account_id = a.account_id\n"
           "GROUP BY a.account_id\n")
PICKED = ("SELECT COUNT(a.account_id) AS orders\n"
          "FROM accounts a JOIN orders o ON o.account_id = a.account_id\n"
          "WHERE a.account_id = 3\n")


@pytest.fixture
def declared(tmp_path, isolated_home):
    """The club with no key in the database and none measured: only a
    confirmed contract says accounts is one row per account_id."""
    root = project(tmp_path / "club")
    (root / "contracts").mkdir()
    (root / "contracts" / "accounts.yaml").write_text(CONTRACT, encoding="utf-8")
    for name, sql in (("avg", AVG_PER_ACCOUNT), ("grouped", GROUPED),
                      ("picked", PICKED)):
        (root / "q" / f"{name}.sql").write_text(sql, encoding="utf-8")
    return root


def accounts(doc):
    return [c for c in fanout(doc) if c["metrics"].get("table") == "accounts"]


# -- the key holds: the verdict clears, and says the key was checked ------------------

def test_a_contract_key_checked_on_the_data_settles_an_average(declared):
    code, doc = verify(declared, "q/avg.sql")
    [acc] = accounts(doc)
    assert acc["status"] == "pass" and acc["metrics"]["avg_within_key"] is True
    assert acc["metrics"]["key_source"] == "contract"
    assert acc["metrics"]["reconfirmed"] is True and acc["metrics"]["rows_now"] == 60
    assert acc["why"].endswith("(key account_id: declared in a contract; "
                               "re-confirmed on the data now over 60 rows)")
    assert code == 0


@pytest.mark.parametrize("rel, how", [("q/grouped.sql", "grouped by its key"),
                                      ("q/picked.sql", "one row picked")])
def test_a_contract_key_checked_on_the_data_settles_a_count_of_joined_rows(
        declared, rel, how):
    code, doc = verify(declared, rel)
    [acc] = accounts(doc)
    assert acc["status"] == "pass", acc
    assert acc["metrics"]["counts_joined_rows"] == how
    assert acc["metrics"]["reconfirmed"] is True
    assert "declared in a contract; re-confirmed on the data now over 60 rows" in acc["why"]
    assert code == 0


def _count_star(root, keys, budget=10):
    cfg = P.load_config(str(root))
    adapter = adapters.connect(str(root), "club", cfg["connections"])
    try:
        runner = RC.Runner(adapter, "sqlite", 100, 5_000, time.monotonic(),
                           max_probes=budget)
        return RC.check_count_star(COUNT_STAR, runner, keys, "share.sql", "club")
    finally:
        adapter.close()


@pytest.mark.parametrize("source", [RC.CONTRACT, RC.DBT])
def test_a_declared_key_checked_on_the_data_settles_count_star(
        tmp_path, isolated_home, source):
    """(The static rule already reads a contract's keys itself; through
    verify this pass matters for a key it can't see, such as a dbt test's
    on a name only the connection resolves.)"""
    root = colour_project(tmp_path / "h", primary_key=False)
    keys = (RC.KeyIndex({"colours": [["id"]]}) if source == RC.CONTRACT
            else RC.KeyIndex({}, [(RC.DBT, {"colours": [["id"]]})]))
    [line] = _count_star(root, keys)
    assert line.status == "pass" and line.metrics["reconfirmed"] is True
    assert "re-confirmed on the data now over" in line.why
    import sqlite3
    con = sqlite3.connect(root / "heroes.sqlite")
    con.execute("INSERT INTO colours SELECT * FROM colours LIMIT 1")
    con.commit()
    con.close()
    [line] = _count_star(root, keys)
    assert line.status == "not_applicable" and line.metrics["reconfirmed"] is False
    assert "its values repeat (" in line.why
    [line] = _count_star(root, keys, budget=0)
    assert line.status == "not_verified" and RC.not_reconfirmed(line)


def test_the_databases_own_key_needs_no_check(tmp_path, isolated_home):
    root = project(tmp_path / "club", primary_key=True)
    (root / "q" / "avg.sql").write_text(AVG_PER_ACCOUNT, encoding="utf-8")
    code, doc = verify(root, "q/avg.sql")
    [acc] = accounts(doc)
    assert acc["status"] == "pass" and acc["metrics"]["key_source"] == "database"
    assert "reconfirmed" not in acc["metrics"]


def test_a_declared_key_that_only_raises_is_used_as_declared(declared):
    """No verdict clears here (SUM over the repeated accounts): no check is
    asked, and the finding is raised on the contract's key."""
    code, doc = verify(declared, "q/wrong.sql")
    [acc] = accounts(doc)
    assert acc["status"] == "fail" and acc["metrics"]["key_source"] == "contract"
    assert "reconfirmed" not in acc["metrics"]
    assert code == 1


# -- the key doesn't hold: nothing clears; the finding stays and says why --------------

@pytest.mark.parametrize("rel", ["q/avg.sql", "q/grouped.sql"])
def test_a_contract_key_that_repeats_clears_nothing(declared, rel):
    change(declared, "INSERT INTO accounts VALUES (3, 'north', 99)")
    code, doc = verify(declared, rel)
    [acc] = accounts(doc)
    assert acc["status"] == "fail", acc
    assert acc["metrics"]["reconfirmed"] is False
    assert ("(the key account_id declared by a contract doesn't hold on the data: "
            "its values repeat (61 rows, 60 different values))") in acc["why"]
    assert code == 1


def test_one_picked_account_that_repeats_is_still_a_finding(declared):
    """Account 3 is two rows now: the WHERE doesn't pick one row, so the
    count of joined rows isn't settled (before any key check)."""
    change(declared, "INSERT INTO accounts VALUES (3, 'north', 99)")
    code, doc = verify(declared, "q/picked.sql")
    [acc] = accounts(doc)
    assert acc["status"] == "fail" and code == 1


# -- P15: the check can't run (budget): a warning, not a pass, not a finding ----------

def _checks(root, sql, budget, keys=None):
    cfg = P.load_config(str(root))
    adapter = adapters.connect(str(root), "club", cfg["connections"])
    try:
        if keys is None:
            keys = keylookup.result_keys(str(root), None, P.load_contracts(str(root))
                                         if hasattr(P, "load_contracts") else {},
                                         None, sql, "sqlite", adapter, "club",
                                         cfg["connections"])
        runner = RC.Runner(adapter, "sqlite", 100, 10_000, time.monotonic(),
                           max_probes=budget)
        return RC.check_fanout(RC.parse_shape(sql, "sqlite"), runner, keys,
                               "q", "club"), runner
    finally:
        adapter.close()


@pytest.mark.parametrize("source", [RC.CONTRACT, RC.DBT])
def test_over_budget_the_declared_key_is_a_warning(declared, source):
    if source == RC.CONTRACT:
        keys = RC.KeyIndex({"accounts": [["account_id"]]})
    else:
        keys = RC.KeyIndex({}, [(RC.DBT, {"accounts": [["account_id"]]})])
    found, runner = _checks(declared, AVG_PER_ACCOUNT, 0, keys)
    [acc] = [f for f in found if f.metrics.get("table") == "accounts"]
    assert acc.status == "not_verified"
    assert acc.metrics["reconfirmed"] is False and acc.metrics["key_source"] == source
    where = "a contract" if source == RC.CONTRACT else "a dbt test"
    assert acc.why == (f"the key accounts (account_id) declared by {where} wasn't "
                       "re-confirmed on the data, so it settles nothing: the result "
                       "checks' budget of 0 extra queries per verify was used up "
                       "before this check could run")
    assert RC.not_reconfirmed(acc)
    # With room for the check, the same key clears it.
    found, _ = _checks(declared, AVG_PER_ACCOUNT, 5, keys)
    [acc] = [f for f in found if f.metrics.get("table") == "accounts"]
    assert acc.status == "pass" and acc.metrics["reconfirmed"] is True


def test_over_budget_the_receipt_says_not_verified_and_exit_is_unchanged(
        declared, monkeypatch):
    """Through verify: the check is the only extra query the AVG needs; with
    a budget of 1 used up by the orders measurement it can't run."""
    from truequery import report
    keys = RC.KeyIndex({"accounts": [["account_id"]]})
    found, _ = _checks(declared, AVG_PER_ACCOUNT, 0, keys)
    lines = report.result_not_verified_lines(found)
    assert any(line.startswith("Not verified result/join-fanout on ") for line in lines)
    assert not any("wasn't re-confirmed" in line
                   for line in report.result_not_checked_lines(found))


def test_the_hook_takes_a_declared_unconfirmed_key_as_not_a_clean_pass(
        declared, monkeypatch):
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (0,))
    sql = (declared / "q" / "avg.sql").read_text()
    outcome = hookquery.run_check(str(declared), P.load_config(str(declared)), {},
                                  connection="club", sql=sql, rel="q/avg.sql",
                                  deadline=hookquery.Deadline())
    # A declared key's check can't run only past a limit: said as a cap,
    # and never a clean pass.
    assert outcome.status == "not_run"
    assert outcome.reason == "a cap stopped a check"
