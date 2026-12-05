"""The result checks' probe budget: at most RC.MAX_PROBES extra queries per
`verify --query`. A query the budget or the time cap stops is reported as
not verified, with the reason, never skipped silently; the run's evidence
record carries the probe count and time (counts and milliseconds only)."""

from __future__ import annotations

import json

import pytest

import answercheck_fixture as F
from resultcheck_shop import by_rule, run_cli
from truequery import resultcheck as RC

pytest.importorskip("duckdb")

NULL_SHAPE = ("SELECT country FROM tracks WHERE elevation IS NOT NULL "
              "ORDER BY elevation DESC LIMIT 1")
FEMALE = ("SELECT SUM(CASE WHEN gender = 'Female' THEN 1 ELSE 0 END) AS women "
          "FROM members")


@pytest.fixture
def proj(tmp_path):
    return F.make(tmp_path / "p")


@pytest.fixture(params=["lite", "duck"])
def conn(request):
    return request.param


def q(root, monkeypatch, conn, sql, *extra):
    code, out, err = run_cli(["verify", "--connection", conn, "--sql", sql,
                              *extra, "--json"], monkeypatch, root)
    assert out.strip(), err
    return code, json.loads(out), err


def evidence(root):
    path = root / ".truequery" / "evidence.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def test_probe_summary_in_record(proj, monkeypatch, conn):
    _, doc, _ = q(proj, monkeypatch, conn, NULL_SHAPE)
    probes = doc["evidence_record"]["probes"]
    assert set(probes) == {"probes", "probe_ms", "probe_budget",
                           "refused_budget", "refused_time", "failed"}
    assert probes["probe_budget"] == RC.MAX_PROBES
    assert 1 <= probes["probes"] <= RC.MAX_PROBES
    assert probes["refused_budget"] == probes["refused_time"] == 0
    assert isinstance(probes["probe_ms"], (int, float)) and probes["probe_ms"] >= 0
    # every probe that ran is in the query list (plus the query itself)
    assert len(doc["evidence_record"]["queries"]) == probes["probes"] + 1
    (rec,) = [r for r in evidence(proj) if r.get("kind") == "query_check"]
    assert rec["probes"] == probes
    # counts only: no value from the data
    assert "'F'" not in json.dumps(rec) and "track 1" not in json.dumps(rec)


@pytest.mark.parametrize("budget", [0, 1, 2, 3])
def test_budget_never_silent(proj, monkeypatch, conn, budget):
    monkeypatch.setattr(RC, "MAX_PROBES", budget)
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (budget,))
    for sql in (NULL_SHAPE, FEMALE):
        _, doc, _ = q(proj, monkeypatch, conn, sql)
        probes = doc["evidence_record"]["probes"]
        assert probes["probes"] <= budget
        checks = doc["result_checks"]
        if probes["refused_budget"]:
            # the reason reaches the agent: in a not-verified check, or in
            # the empty-result diagnosis
            texts = [c["why"] for c in checks
                     if c["status"] in ("not_verified", "fail")]
            assert any("budget of" in t for t in texts), checks
        # never a finding that rests on a probe that didn't run
        for c in by_rule(doc, "result/null-input-column"):
            assert c["status"] != "fail" or budget >= 2


def test_null_input_without_row_count_is_not_a_finding(proj, monkeypatch, conn):
    """The existence probe finds no non-NULL value, but the budget stops the
    row count: the table may be empty, so it's not verified, not a fail."""
    from truequery import answercheck as AC
    real = RC.Runner.run

    def run(self, sql, purpose):
        if purpose.startswith(AC.NULL_INPUT) and "COUNT(" in sql.upper():
            self.attempts = self.max_probes
        return real(self, sql, purpose)
    monkeypatch.setattr(RC.Runner, "run", run)
    _, doc, _ = q(proj, monkeypatch, conn,
                  "SELECT name FROM tracks ORDER BY elevation")
    (f,) = by_rule(doc, "result/null-input-column")
    assert f["status"] == "not_verified", f
    assert "budget of" in f["why"]


def test_value_hints_say_when_capped(proj, monkeypatch, conn):
    """The literal is checked, but the top-values query is over budget: the
    screen says the values weren't shown and why."""
    from truequery import answercheck as AC
    real = RC.Runner.run

    def run(self, sql, purpose):
        if purpose.startswith(f"{AC.VALUE} values"):
            self.attempts = self.max_probes
        return real(self, sql, purpose)
    monkeypatch.setattr(RC.Runner, "run", run)
    code, out, _ = run_cli(["verify", "--connection", conn, "--sql", FEMALE],
                           monkeypatch, proj)
    assert code == 1
    assert "no row in members has gender = 'Female'" in out
    assert "values in members.gender: not shown: the result checks' budget" in out
    assert "'F' 20" not in out


def test_filter_diagnosis_names_the_cap(proj, monkeypatch, conn):
    real = RC.Runner.run

    def run(self, sql, purpose):
        if purpose.startswith("empty-result filter"):
            self.attempts = self.max_probes
        return real(self, sql, purpose)
    monkeypatch.setattr(RC.Runner, "run", run)
    _, doc, _ = q(proj, monkeypatch, conn, NULL_SHAPE)
    (empty,) = by_rule(doc, RC.EMPTY)
    assert empty["status"] == "fail"
    assert ("which WHERE condition removed everything was not checked: the "
            "result checks' budget" in empty["why"]), empty["why"]
    assert "not a simple one-table condition" not in empty["why"]


def _budget(monkeypatch, n):
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (n,))


def test_each_refused_check_says_so(proj, monkeypatch, conn):
    """Budget 0: every check that needs a probe is not verified, and each
    one names the budget (not only some check)."""
    _budget(monkeypatch, 0)
    _, doc, _ = q(proj, monkeypatch, conn,
                  "SELECT name FROM tracks WHERE country = 'Atlantis' "
                  "ORDER BY elevation")
    for rule in ("result/value-not-in-column", "result/null-input-column"):
        (f,) = by_rule(doc, rule)
        assert f["status"] == "not_verified", f
        assert "budget of 0 extra queries per verify" in f["why"], f
    (empty,) = by_rule(doc, RC.EMPTY)
    assert empty["status"] == "not_verified" and "budget of 0" in empty["why"]
    assert doc["evidence_record"]["probes"]["probes"] == 0
    assert doc["evidence_record"]["probes"]["refused_budget"] >= 3


def test_budget_of_one_reads_right(proj, monkeypatch, conn):
    _budget(monkeypatch, 1)
    _, doc, _ = q(proj, monkeypatch, conn, FEMALE)
    texts = " ".join(c["why"] for c in doc["result_checks"])
    assert "budget of 1 extra query per verify" in texts
    assert "1 extra queries" not in texts


def test_time_cap_refusals_counted(proj, monkeypatch, conn):
    monkeypatch.setattr(RC.Runner, "left_ms", lambda self: 0)
    _, doc, _ = q(proj, monkeypatch, conn, NULL_SHAPE)
    probes = doc["evidence_record"]["probes"]
    assert probes["probes"] == 0 and probes["refused_time"] >= 2
    assert probes["refused_budget"] == 0
    for rule in ("result/null-input-column", RC.EMPTY):
        (f,) = by_rule(doc, rule)
        assert f["status"] == "not_verified", f
        assert "time cap was used up" in f["why"], f


def test_case_only_probe_capped_keeps_the_reason(proj, monkeypatch, conn):
    """The literal is missing, but the case-insensitive probe is over budget:
    `why` (and so --json and the receipt) says it wasn't checked, and the
    metrics don't claim it isn't a case-only match. No value in `why`."""
    from truequery import answercheck as AC
    real = RC.Runner.run

    def run(self, sql, purpose):
        if purpose.startswith(AC.VALUE) and "LOWER(" in sql.upper():
            self.attempts = self.max_probes
        return real(self, sql, purpose)
    monkeypatch.setattr(RC.Runner, "run", run)
    _, doc, _ = q(proj, monkeypatch, conn,
                  "SELECT member_id FROM members WHERE status = 'ACTIVE'")
    (f,) = [c for c in by_rule(doc, "result/value-not-in-column")
            if c["status"] == "fail"]
    assert ("a match that differs only in case was not checked (the result "
            "checks' budget" in f["why"]), f["why"]
    assert f["metrics"]["case_only"] is None
    assert "Active" not in f["why"] and "Active" not in json.dumps(f["metrics"])


def test_metric_runs_before_the_automatic_checks(tmp_path, monkeypatch):
    """Budget 1: the --metric check the user asked for gets it; the
    automatic checks are the ones left not verified. It is still listed
    last."""
    from resultcheck_shop import make_shop
    from test_result_metric import add_metrics
    shop = add_metrics(make_shop(tmp_path))
    _budget(monkeypatch, 1)
    code, out, err = run_cli(
        ["verify", "--sql", "SELECT SUM(amount) AS revenue FROM orders "
         "WHERE status = 'paid'", "--metric", "revenue", "--json"],
        monkeypatch, shop)
    doc = json.loads(out)
    (m,) = by_rule(doc, "result/metric-reconciles")
    assert m["status"] == "pass", m
    assert doc["result_checks"][-1]["rule"] == "result/metric-reconciles"
    assert any("budget of 1" in c["why"] for c in doc["result_checks"]
               if c["status"] == "not_verified")


def test_reconcile_record_has_probes(tmp_path, monkeypatch):
    from resultcheck_shop import make_shop
    shop = make_shop(tmp_path)
    code, out, _ = run_cli(["verify", "--reconcile", "orders", "orders",
                            "--keys", "id", "--expect", "equal", "--json"],
                           monkeypatch, shop)
    assert code == 0
    (rec,) = [r for r in evidence(shop) if r.get("kind") == "reconcile"]
    assert rec["probes"]["probes"] >= 1
    assert rec["probes"]["probe_budget"] == RC.MAX_PROBES
