"""W3-4, from W2-7's review (R2-2): the catalog reads that tell which
table a name is, for a key from the dbt manifest or the measured facts,
count in the result checks' query budget and are listed in the evidence's
`queries`. Without a manifest or facts, none is sent."""

from __future__ import annotations

import json

import pytest

from truequery import dbtmanifest as DM, keylookup
from truequery import resultcheck as RC

from test_dbt_manifest import planted, run
from test_w3_4_measured_keys import club, project, verify  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def _fresh():
    keylookup.clear_cache()
    DM._CACHE.clear()
    yield
    keylookup.clear_cache()
    DM._CACHE.clear()


def record(root) -> dict:
    return json.loads((root / ".truequery" / "evidence.jsonl")
                      .read_text().splitlines()[-1])


def lookups(rec: dict) -> list[str]:
    return [q["purpose"] for q in rec["queries"]
            if q["purpose"].startswith("key lookup:")]


def test_duckdb_manifest_reads_are_counted_and_listed(tmp_path):
    root = planted(tmp_path)
    code, out, _ = run(root, "verify", "--query", "models/customer_revenue.sql",
                       "--json")
    rec = record(root)
    found = lookups(rec)
    assert found[0] == "key lookup: the open database's name"
    assert found.count("key lookup: the open database's name") == 1
    assert "key lookup: which table main.orders is" in found
    # Every query listed was counted, the original one apart.
    extra = [q for q in rec["queries"] if q["purpose"] != "query"]
    assert rec["probes"]["probes"] == len(extra)
    assert json.loads(out)["evidence_record"]["probes"] == rec["probes"]


def test_measured_reads_are_counted_and_listed(club):  # noqa: F811
    verify(club, "q/wrong.sql")
    rec = record(club)
    assert "key lookup: which table accounts is" in lookups(rec)
    extra = [q for q in rec["queries"] if q["purpose"] != "query"]
    assert rec["probes"]["probes"] == len(extra)


def test_without_a_manifest_or_facts_no_lookup_is_sent(tmp_path, isolated_home):
    root = project(tmp_path / "bare")
    verify(root, "q/wrong.sql")
    rec = record(root)
    assert lookups(rec) == []
    extra = [q for q in rec["queries"] if q["purpose"] != "query"]
    assert rec["probes"]["probes"] == len(extra)


class _Adapter:
    dialect = "sqlite"

    def __init__(self):
        self.sent = 0

    def introspect_schema(self, schema=None, tables=None):
        self.sent += 1
        return []


def test_a_read_past_the_budget_is_not_sent():
    adapter = _Adapter()
    runner = RC.Runner(adapter, "sqlite", 10, 1_000, 0.0, max_probes=1)
    reads = keylookup.CatalogReads()
    import sqlglot
    node = next(sqlglot.parse_one("SELECT * FROM t").find_all(sqlglot.exp.Table))
    keylookup._resolve(adapter, node, {}, reads)       # before the checks
    assert adapter.sent == 1 and runner.attempts == 0
    runner.adopt(reads)
    assert runner.attempts == 1
    assert [q["purpose"] for q in runner.queries] == ["key lookup: which table t is"]
    assert keylookup._resolve(adapter, node, {}, reads) is None
    assert adapter.sent == 1 and runner.attempts == 1
    runner.adopt(reads)                                  # twice: counted once
    assert runner.attempts == 1
