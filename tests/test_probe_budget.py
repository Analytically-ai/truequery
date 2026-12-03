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
                           "refused_budget", "refused_time"}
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
