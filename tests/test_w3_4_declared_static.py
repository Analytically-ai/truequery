"""W3-4 amendment 3 (owner, 2026-12-24): a static finding that only a
declared key (a contract's, a dbt test's in schema YAML or the manifest)
keeps quiet. Offline (`detect`, `review`, the per-edit hook) still trusts
the key, and says so in one line: "cleared by a declared key, not checked
against the data." With the data (`verify --query`, the hook's result
checks) the key is checked first, inside the budget: it holds, a pass
line "re-confirmed on the data"; it repeats, the static finding; the check
can't run, the warning that the key wasn't re-confirmed. Not for
`sql/count-star-after-left-join` (the owner's split, round 5): there
verify and the hook give the static rule, and verify prints the line."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from truequery import hookquery
from truequery import project as P
from truequery import resultcheck as RC

from test_w3_4_measured_keys import colour_project, run

LINE = "cleared by a declared key, not checked against the data."
CONTRACT = ("version: 2\ndataset: colours\ntable: colours\n"
            "grain: one row per colour\nkeys: [id]\n")
SCHEMA_YML = ("version: 2\nmodels:\n  - name: colours\n    columns:\n"
              "      - name: id\n        tests: [unique]\n")
# A bare column grouped by a declared code (no column named as the key).
GROUPED = ("SELECT s.code, s.title, COUNT(*) AS n\n"
           "FROM shades s JOIN heroes h ON h.colour_id = s.colour_ref\n"
           "GROUP BY s.code\n")
SHADES = ("version: 2\ndataset: shades\ntable: shades\n"
          "grain: one row per code\nkeys: [code]\n")


def declared(tmp_path, how="contract") -> Path:
    root = colour_project(tmp_path / "h", primary_key=False)
    if how == "contract":
        (root / "contracts").mkdir()
        (root / "contracts" / "colours.yaml").write_text(CONTRACT, encoding="utf-8")
    elif how == "yaml":
        (root / "dbt_project.yml").write_text("name: h\nversion: '1'\n", encoding="utf-8")
        (root / "models").mkdir()
        (root / "models" / "schema.yml").write_text(SCHEMA_YML, encoding="utf-8")
    return root


def shades(root: Path, *, repeat=False) -> None:
    con = sqlite3.connect(root / "heroes.sqlite")
    con.execute("CREATE TABLE shades (code TEXT, title TEXT, colour_ref INTEGER)")
    con.executemany("INSERT INTO shades VALUES (?, ?, ?)",
                    [(f"c{i}", f"shade {i}", i) for i in range(1, 31)])
    if repeat:
        con.execute("INSERT INTO shades VALUES ('c3', 'another', 3)")
    con.commit()
    con.close()
    (root / "contracts").mkdir(exist_ok=True)
    (root / "contracts" / "shades.yaml").write_text(SHADES, encoding="utf-8")
    (root / "grouped.sql").write_text(GROUPED, encoding="utf-8")


def repeat_colour(root: Path) -> None:
    con = sqlite3.connect(root / "heroes.sqlite")
    con.execute("INSERT INTO colours SELECT * FROM colours WHERE id = 3")
    con.commit()
    con.close()


def verify(root, rel):
    code, out, err = run(root, "verify", "--query", rel, "--json")
    assert out.strip().startswith("{"), out + err
    return code, json.loads(out)


def cleared(doc, rule=RC.COUNT_STAR):
    return [c for c in doc["result_checks"] if c["rule"] == rule
            and c["metrics"].get("declared_clear")]


# -- offline: trusted, and said in one line ------------------------------------------

@pytest.mark.parametrize("how, source", [("contract", "a contract"),
                                         ("yaml", "a dbt test")])
def test_detect_says_a_declared_key_cleared_it(tmp_path, isolated_home, how, source):
    root = declared(tmp_path, how)
    code, out, _ = run(root, "detect", "share.sql")
    assert code == 0 and "[sql/count-star-after-left-join]" not in out
    assert out.splitlines()[-1] == (
        "Not checked  sql/count-star-after-left-join on share.sql:1 (key colours "
        f"(id) from {source}): {LINE}")


def test_review_receipt_has_the_line_once(tmp_path, isolated_home):
    root = declared(tmp_path)
    code, out, _ = run(root, "review", "share.sql")
    assert out.count(LINE) == 1, out
    assert ("Not checked  sql/count-star-after-left-join on share.sql:1 (key colours "
            f"(id) from a contract): {LINE}") in out


def test_no_line_without_a_declared_key(tmp_path, isolated_home):
    root = declared(tmp_path, "none")
    code, out, _ = run(root, "detect", "share.sql")
    assert code == 1 and LINE not in out
    code, out, _ = run(root, "review", "share.sql")
    assert LINE not in out


def test_no_line_when_the_join_is_off_the_key(tmp_path, isolated_home):
    root = declared(tmp_path)
    (root / "share.sql").write_text(
        "SELECT COUNT(*) AS n FROM heroes h LEFT JOIN colours c ON c.label = h.name\n",
        encoding="utf-8")
    code, out, _ = run(root, "detect", "share.sql")
    assert code == 1 and LINE not in out


def test_no_line_when_a_key_named_column_is_grouped_too(tmp_path, isolated_home):
    """`GROUP BY c.id` clears the bare column by its name alone: not only by
    the declared key, so no line."""
    root = declared(tmp_path)
    (root / "g.sql").write_text(
        "SELECT c.id, c.label, COUNT(h.id) FROM colours c JOIN heroes h "
        "ON h.colour_id = c.id GROUP BY c.id\n", encoding="utf-8")
    code, out, _ = run(root, "detect", "g.sql")
    assert code == 0 and LINE not in out


def test_group_by_bare_column_cleared_by_a_declared_code(tmp_path, isolated_home):
    root = declared(tmp_path, "none")
    shades(root)
    code, out, _ = run(root, "detect", "grouped.sql")
    assert code == 0
    assert ("sql/group-by-bare-column on grouped.sql:1 (key shades (code) from a "
            f"contract): {LINE}") in out


# -- with the data: COUNT(*) stays the static rule (the split, round 5) ------------

@pytest.mark.parametrize("how, source", [("contract", "a contract"),
                                         ("yaml", "a dbt test")])
def test_verify_trusts_the_declared_key_for_count_star_and_says_so(
        tmp_path, isolated_home, how, source):
    """The owner's split: no check on the data for COUNT(*) over an outer
    join in verify; a declared key keeps it quiet as offline, and the
    receipt says so in the offline line (and --json lists it)."""
    root = declared(tmp_path, how)
    code, doc = verify(root, "share.sql")
    assert not [c for c in doc["result_checks"] if c["rule"] == RC.COUNT_STAR]
    assert doc["declared_clears"] == [
        f"sql/count-star-after-left-join on share.sql:1 (key colours (id) from {source})"]
    assert code == 0
    code, out, _ = run(root, "verify", "--query", "share.sql")
    assert ("Not checked  sql/count-star-after-left-join on share.sql:1 (key colours "
            f"(id) from {source}): {LINE}") in out
    assert "checked on the data" not in out


def test_verify_keeps_trusting_a_declared_key_that_repeats(tmp_path, isolated_home):
    """As on W2-7: the static rule reads the key as declared; the line
    says it wasn't checked against the data. W3-4b is to check it."""
    root = declared(tmp_path)
    repeat_colour(root)
    code, doc = verify(root, "share.sql")
    assert not [c for c in doc["result_checks"] if c["rule"] == RC.COUNT_STAR]
    assert code == 0 and doc["declared_clears"]
    code, out, _ = run(root, "detect", "share.sql")
    assert code == 0 and LINE in out


def test_verify_with_no_budget_sends_no_count_star_query(tmp_path, isolated_home):
    from truequery import adapters, engine as E
    root = declared(tmp_path)
    sql = (root / "share.sql").read_text()
    clears = E.check_file_full(str(root / "share.sql"), dialect="sqlite",
                               text=sql, root=str(root))[3]
    cfg = P.load_config(str(root))
    adapter = adapters.connect(str(root), "club", cfg["connections"])
    try:
        import time
        runner = RC.Runner(adapter, "sqlite", 100, 5_000, time.monotonic(),
                           max_probes=0)
        assert [c["rule"] for c in clears] == [RC.COUNT_STAR]
        assert RC.check_declared_clears(clears, runner, "share.sql", "club") == []
        assert runner.attempts == 0
    finally:
        adapter.close()


def test_verify_group_by_on_a_declared_code(tmp_path, isolated_home):
    root = declared(tmp_path, "none")
    shades(root)
    code, doc = verify(root, "grouped.sql")
    [line] = cleared(doc, "sql/group-by-bare-column")
    assert line["status"] == "pass" and code == 0
    assert "the key of shades (code) is in the GROUP BY" in line["why"]


def test_verify_group_by_on_a_declared_code_that_repeats(tmp_path, isolated_home):
    root = declared(tmp_path, "none")
    shades(root, repeat=True)
    code, doc = verify(root, "grouped.sql")
    [line] = cleared(doc, "sql/group-by-bare-column")
    assert line["status"] == "fail" and code == 1
    assert "doesn't hold on the data: its values repeat (31 rows" in line["why"]


def test_without_a_declared_key_verify_gives_the_static_finding(tmp_path, isolated_home):
    """No declared key: no line, and the static finding stands in verify
    (the split: no count on the data, even for this lookup)."""
    root = declared(tmp_path, "none")
    code, doc = verify(root, "share.sql")
    assert not cleared(doc) and doc["declared_clears"] == []
    assert RC.COUNT_STAR in [f["rule"] for f in doc["static_findings"]]
    assert not [c for c in doc["result_checks"] if c["rule"] == RC.COUNT_STAR]
    assert code == 1


# -- the hook's result checks ---------------------------------------------------------

def _hook(root, rel="share.sql"):
    return hookquery.run_check(str(root), P.load_config(str(root)), {},
                               connection="club", sql=(root / rel).read_text(),
                               rel=rel, deadline=hookquery.Deadline())


def test_the_hook_passes_a_declared_key_that_holds(tmp_path, isolated_home):
    outcome = _hook(declared(tmp_path))
    assert outcome.status == "clean"


def test_the_hook_trusts_a_declared_key_that_repeats_as_offline(tmp_path, isolated_home):
    """The split: the hook's result checks don't decide COUNT(*) either."""
    root = declared(tmp_path)
    repeat_colour(root)
    outcome = _hook(root)
    assert outcome.status == "clean" and RC.COUNT_STAR not in outcome.open_slugs


def test_sql_inside_python_gets_the_line_at_its_python_line(tmp_path, isolated_home):
    root = declared(tmp_path)
    (root / "q.py").write_text(
        "import sqlite3\ncon = sqlite3.connect('heroes.sqlite')\n"
        "rows = con.execute(\"SELECT COUNT(*) AS n FROM heroes h LEFT JOIN colours c "
        "ON c.id = h.colour_id\").fetchall()\n", encoding="utf-8")
    code, out, _ = run(root, "detect", "q.py")
    assert code == 0
    assert ("Not checked  sql/count-star-after-left-join on q.py:3 (key colours (id) "
            f"from a contract): {LINE}") in out
    code, out, _ = run(root, "review", "q.py")
    assert out.count(LINE) == 1


def test_one_statement_cleared_one_flagged(tmp_path, isolated_home):
    root = declared(tmp_path)
    (root / "two.sql").write_text(
        "SELECT COUNT(*) FROM heroes h LEFT JOIN colours c ON c.id = h.colour_id;\n"
        "SELECT COUNT(*) FROM heroes h LEFT JOIN powers p ON p.id = h.power_id;\n",
        encoding="utf-8")
    code, out, _ = run(root, "detect", "two.sql")
    assert code == 1 and "two.sql:2:" in out
    assert ("sql/count-star-after-left-join on two.sql:1 (key colours (id) from a "
            f"contract): {LINE}") in out
