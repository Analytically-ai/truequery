"""W3-4 fix round 4: COUNT(*) over an outer join, decided on the data.

In verify --query and the hook, `sql/count-star-after-left-join` is decided
by one counting query per outer join, inside the result checks' budget,
with the query's own ON as written and its filters on the kept side:

1. the join keeps one row per kept row (rows before the join = rows after
   it), else the finding stands;
2. the kept side's ON values repeat (many kept rows share one joined row:
   the lookup way), else the join goes from a parent to its children and
   the finding stands;
3. both hold: a pass that says it was checked on the data. A key, from any
   source, no longer settles it. The budget or the time cap runs out
   first: a warning, never a pass.

Review round 2's blockers and S-a, each on a generic shop written for these
tests: an unqualified column of the joined table (R2-B1), no key known for
the kept side or a view on it (R2-B2), a CTE that changes the key (R2-B3), a
text key compared with a number (S-a). Offline checks are unchanged.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from test_w3_4_measured_keys import run
from truequery import resultcheck as RC

COUNT_STAR = "sql/count-star-after-left-join"
LINE = "cleared by a declared key, not checked against the data."
CHECKED = "checked on the data"

HEAD = ("SELECT c.region_code, MAX({a}.name) AS region, COUNT(*) AS customers "
        "FROM customers c LEFT JOIN {j} GROUP BY c.region_code\n")
UNQUALIFIED = HEAD.format(a="r", j="regions r ON r.rcode = label")
UNQUALIFIED_UPPER = HEAD.format(a="r", j="regions r ON r.rcode = UPPER(label)")
LOOKUP = HEAD.format(a="r", j="regions r ON r.rcode = c.region_code")
LOOKUP_UNQUALIFIED_KEPT = HEAD.format(a="r", j="regions r ON r.rcode = region_code")
CTE_UPPER = ("WITH rr AS (SELECT UPPER(rcode) AS rcode, name FROM regions) "
             + HEAD.format(a="rr", j="rr ON rr.rcode = c.region_code"))
CTE_PLAIN = ("WITH rr AS (SELECT rcode, name FROM regions) "
             + HEAD.format(a="rr", j="rr ON rr.rcode = c.region_code"))
NUMBER = ("SELECT c.n, MAX(r.name) AS region, COUNT(*) AS customers FROM customers c "
          "LEFT JOIN regions r ON r.rcode = c.n GROUP BY c.n\n")
TEXT = NUMBER.replace("r.rcode = c.n", "r.rcode = c.ncode")
PARENT = ("SELECT c.cust_code, COUNT(*) AS order_count FROM customers c "
          "LEFT JOIN orders o ON o.cust_code = c.cust_code GROUP BY c.cust_code\n")
PARENT_VIEW = PARENT.replace("FROM customers c", "FROM v_customers c")
LINES = ("SELECT o.cust_code, COUNT(*) AS line_count FROM order_lines l "
         "LEFT JOIN orders o ON o.order_no = l.order_no GROUP BY o.cust_code\n")
LINES_VIEW = LINES.replace("FROM order_lines l", "FROM v_lines l")
ONE_TO_ONE = ("SELECT o.order_no, COUNT(*) AS n FROM orders o "
              "LEFT JOIN order_notes t ON t.order_no = o.order_no GROUP BY o.order_no\n")
FILTERED = ("SELECT r.name, COUNT(*) AS n FROM customers c LEFT JOIN regions r "
            "ON r.rcode = c.region_code WHERE c.region_code <> 'R99' GROUP BY r.name\n")
CHAIN = ("SELECT c.cust_code, COUNT(*) AS n FROM regions r RIGHT JOIN customers c "
         "ON r.rcode = c.region_code LEFT JOIN kinds k ON k.kind = r.kind "
         "GROUP BY c.cust_code\n")
FULL = ("SELECT COUNT(*) AS n FROM customers c FULL JOIN regions r "
        "ON r.rcode = c.region_code\n")

KEYS = {"regions": [["rcode"]], "orders": [["order_no"], ["cust_code"]],
        "order_lines": [["line_no"]], "order_notes": [["order_no"]], "kinds": [["kind"]]}


def shop(root: Path, *, keys: str = "none") -> Path:
    """keys: none, database, contract, measured, or measured-orders (only
    orders measured). customers has no key anywhere."""
    root.mkdir(parents=True)
    con = sqlite3.connect(root / "shop.sqlite")
    pk, uq = (" PRIMARY KEY", " UNIQUE") if keys == "database" else ("", "")
    con.execute(f"CREATE TABLE regions (rcode TEXT{pk}, label TEXT, name TEXT, kind TEXT)")
    con.execute("CREATE TABLE customers (cust_code TEXT, region_code TEXT, n INTEGER, "
                "ncode TEXT, name TEXT)")
    con.execute(f"CREATE TABLE orders (order_no TEXT{pk}, cust_code TEXT{uq}, amount REAL)")
    con.execute(f"CREATE TABLE order_lines (line_no INTEGER{pk}, order_no TEXT, qty INTEGER)")
    con.execute(f"CREATE TABLE order_notes (order_no TEXT{pk}, note TEXT)")
    con.execute(f"CREATE TABLE kinds (kind TEXT{pk}, kname TEXT)")
    con.execute("CREATE VIEW v_customers AS SELECT * FROM customers")
    con.execute("CREATE VIEW v_lines AS SELECT * FROM order_lines")
    regions = [(f"{p}{i:02d}", f"{p}{i:02d}" if p == "R" and i in (2, 3) else f"l{p}{i}",
                f"region {p}{i}", "a" if i % 2 else "b")
               for p in ("R", "r") for i in range(1, 16)]
    regions += [(c, f"l{c}", f"region {c}", "a") for c in ("1", "01", "2", "3")]
    con.executemany("INSERT INTO regions VALUES (?, ?, ?, ?)", regions)
    con.executemany("INSERT INTO customers VALUES (?, ?, ?, ?, ?)",
                    [(f"C{i:03d}", f"R{1 + i % 15:02d}" if i % 10 else "R99", 1 + i % 3,
                      str(1 + i % 3), f"c{i}") for i in range(1, 101)])
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)",
                    [(f"O{i:03d}", f"C{i:03d}", 10.0 + i) for i in range(1, 61)])
    con.executemany("INSERT INTO order_lines VALUES (?, ?, ?)",
                    [(i, f"O{1 + (i - 1) // 3:03d}", 1 + i % 4) for i in range(1, 151)])
    con.executemany("INSERT INTO order_notes VALUES (?, ?)",
                    [(f"O{i:03d}", f"note {i}") for i in range(1, 41)])
    con.executemany("INSERT INTO kinds VALUES (?, ?)", [("a", "A"), ("b", "B")])
    con.commit()
    con.close()
    (root / "DATA.md").write_text(
        "# Data\n\n```tq-config\ndefault_connection: shop\nconnections:\n"
        "  shop: {kind: sqlite, path: shop.sqlite}\n```\n", encoding="utf-8")
    if keys == "contract":
        contracts(root, KEYS)
    if keys in ("measured", "measured-orders"):
        extra = ["--tables", "orders"] if keys == "measured-orders" else []
        code, out, err = run(root, "init", "--from-db", "shop", "--measure", *extra)
        assert code == 0, out + err
        shutil.rmtree(root / "contracts", ignore_errors=True)
    return root


def contracts(root: Path, keys: dict) -> None:
    (root / "contracts").mkdir(exist_ok=True)
    for table, ks in keys.items():
        listed = ", ".join("[" + ", ".join(k) + "]" for k in ks)
        (root / "contracts" / f"{table}.yaml").write_text(
            f"version: 2\ndataset: {table}\ntable: {table}\n"
            f"grain: one row per {ks[0][0]}\nkeys: [{listed}]\n", encoding="utf-8")


def verify(root: Path, sql: str, name: str = "q.sql"):
    (root / name).write_text(sql, encoding="utf-8")
    code, out, err = run(root, "verify", "--query", name, "--json")
    assert out.strip().startswith("{"), out + err
    doc = json.loads(out)
    static = [f["rule"] for f in doc["static_findings"]]
    lines = [c for c in doc["result_checks"] if c["rule"] == COUNT_STAR]
    return code, static, lines, doc


def text(root: Path, sql: str, name: str = "q.sql"):
    (root / name).write_text(sql, encoding="utf-8")
    code, out, err = run(root, "verify", "--query", name)
    return code, out + err


def flagged(code, static, lines) -> bool:
    return code == 1 and (COUNT_STAR in static
                          or any(x["status"] == "fail" for x in lines))


def passed(code, static, lines) -> bool:
    return (code == 0 and COUNT_STAR not in static and lines
            and all(x["status"] == "pass" and CHECKED in x["why"] for x in lines))


ALL = ["none", "database", "contract", "measured"]


# -- R2-B1: an unqualified column of the joined table ----------------------------------

@pytest.mark.parametrize("keys", ALL)
@pytest.mark.parametrize("sql", [UNQUALIFIED, UNQUALIFIED_UPPER], ids=["label", "upper-label"])
def test_an_unqualified_column_of_the_joined_table_is_flagged(tmp_path, isolated_home,
                                                              keys, sql):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys=keys), sql)
    assert flagged(code, static, lines), (code, static, lines)
    assert not [x for x in lines if x["status"] == "pass"]


@pytest.mark.parametrize("keys", ALL)
def test_the_qualified_lookup_passes_on_the_data(tmp_path, isolated_home, keys):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys=keys), LOOKUP)
    assert passed(code, static, lines), (code, static, lines)


def test_an_unqualified_kept_column_is_not_read_as_the_kept_sides(tmp_path, isolated_home):
    """region_code is only customers' column, but an unqualified name may be
    either side's (R2-B1), so its direction isn't told and the finding
    stays: a false alarm kept on purpose, as on `next`. No query is sent
    that the database would refuse."""
    root = shop(tmp_path / "s")
    code, static, lines, doc = verify(root, LOOKUP_UNQUALIFIED_KEPT)
    assert flagged(code, static, lines), (code, static, lines)
    record = json.loads((root / ".truequery" / "evidence.jsonl").read_text(
        encoding="utf-8").splitlines()[-1])
    assert record["probes"]["failed"] == 0, record["probes"]


# -- R2-B2: no key known for the kept side, a view on it ---------------------------------

@pytest.mark.parametrize("keys", ALL + ["measured-orders"])
@pytest.mark.parametrize("sql", [PARENT, PARENT_VIEW], ids=["table", "view"])
def test_parent_to_child_is_flagged_with_no_key_for_the_kept_side(tmp_path, isolated_home,
                                                                  keys, sql):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys=keys), sql)
    assert flagged(code, static, lines), (code, static, lines)
    assert not [x for x in lines if x["status"] == "pass"]


@pytest.mark.parametrize("keys", ALL + ["measured-orders"])
@pytest.mark.parametrize("sql", [LINES, LINES_VIEW], ids=["table", "view"])
def test_the_lookup_from_lines_passes_through_a_view_too(tmp_path, isolated_home, keys, sql):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys=keys), sql)
    assert passed(code, static, lines), (code, static, lines)


def test_the_parent_line_says_why_with_a_declared_key(tmp_path, isolated_home):
    root = shop(tmp_path / "s", keys="contract")
    code, static, lines, _ = verify(root, PARENT)
    [line] = [x for x in lines if x["status"] == "fail"]
    assert "holds a different c.cust_code" in line["why"], line["why"]
    assert CHECKED not in line["why"]


# -- R2-B3: a CTE that changes the key ----------------------------------------------------

@pytest.mark.parametrize("keys", ALL)
def test_a_cte_that_changes_the_key_is_flagged(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys=keys)
    code, static, lines, _ = verify(root, CTE_UPPER)
    assert flagged(code, static, lines), (code, static, lines)
    assert not [x for x in lines if x["status"] == "pass"]
    code, out = text(root, CTE_UPPER)
    assert "re-confirmed on the data" not in out and CHECKED not in out, out


@pytest.mark.parametrize("keys", ["none", "contract"])
def test_a_cte_that_keeps_the_key_runs_with_the_querys_own_with(tmp_path, isolated_home, keys):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys=keys), CTE_PLAIN)
    assert passed(code, static, lines), (code, static, lines)


# -- S-a: a text key compared with a number ---------------------------------------------

@pytest.mark.parametrize("keys", ALL)
def test_a_text_key_matched_against_a_number_is_flagged(tmp_path, isolated_home, keys):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys=keys), NUMBER)
    assert flagged(code, static, lines), (code, static, lines)
    assert not [x for x in lines if x["status"] == "pass"]


@pytest.mark.parametrize("keys", ALL)
def test_the_same_join_on_equal_types_passes(tmp_path, isolated_home, keys):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys=keys), TEXT)
    assert passed(code, static, lines), (code, static, lines)


# -- what the pass and the finding say ---------------------------------------------------

def test_the_pass_names_both_counts_and_no_key(tmp_path, isolated_home):
    root = shop(tmp_path / "s", keys="contract")
    code, out = text(root, LOOKUP)
    assert code == 0, out
    [line] = [x for x in out.splitlines() if x.startswith("Result ")]
    assert "COUNT(*) counts each row once: checked on the data" in line, line
    assert "100 rows before and after" in line, line
    assert ") (" not in line and "re-confirmed" not in line, line


def test_a_right_join_chain_gives_one_line_without_two_brackets(tmp_path, isolated_home):
    """The review's r_chain shape: each outer join checked on the data, one
    sentence per join, never two key brackets in a row."""
    root = shop(tmp_path / "s", keys="contract")
    code, out = text(root, CHAIN)
    assert code == 0, out
    [line] = [x for x in out.splitlines() if x.startswith("Result ")]
    assert ") (" not in line, line
    assert line.count(CHECKED) == 2, line


def test_the_kept_sides_filters_count(tmp_path, isolated_home):
    code, static, lines, _ = verify(shop(tmp_path / "s"), FILTERED)
    assert passed(code, static, lines), (code, static, lines)
    assert "90 rows before and after" in lines[0]["why"], lines[0]["why"]


def test_one_to_one_stays_a_finding(tmp_path, isolated_home):
    """Each order meets at most one note and no two orders share one: the
    kept side's ON values don't repeat, so the finding stays (a follow-up
    for the owner, as before)."""
    code, static, lines, _ = verify(shop(tmp_path / "s", keys="database"), ONE_TO_ONE)
    assert flagged(code, static, lines), (code, static, lines)


def test_a_full_join_stays_a_finding(tmp_path, isolated_home):
    code, static, lines, _ = verify(shop(tmp_path / "s", keys="database"), FULL)
    assert flagged(code, static, lines), (code, static, lines)


def test_one_counting_query_per_outer_join(tmp_path, isolated_home):
    """The count-star decision costs one extra query per outer join."""
    root = shop(tmp_path / "s")
    for sql, joins in ((LOOKUP, 1), (CHAIN, 2)):
        verify(root, sql)
        record = json.loads((root / ".truequery" / "evidence.jsonl").read_text(
            encoding="utf-8").splitlines()[-1])
        mine = [q for q in record["queries"] if q["purpose"].startswith(COUNT_STAR)]
        assert len(mine) == joins, record["queries"]


# -- the budget runs out first (S-b) ------------------------------------------------------

def low_budget(monkeypatch, n):
    init = RC.Runner.__init__

    def capped(self, *a, **k):
        k["max_probes"] = n
        init(self, *a, **k)
    monkeypatch.setattr(RC.Runner, "__init__", capped)


@pytest.mark.parametrize("keys", ["none", "measured"])
def test_budget_out_leaves_the_finding_and_says_why(tmp_path, isolated_home, monkeypatch,
                                                    capsys, keys):
    from truequery import cli
    root = shop(tmp_path / "s", keys=keys)
    (root / "q.sql").write_text(LOOKUP, encoding="utf-8")
    monkeypatch.chdir(root)
    low_budget(monkeypatch, 0)
    code = cli.main(["verify", "--query", "q.sql", "--json"])
    doc = json.loads(capsys.readouterr().out)
    lines = [c for c in doc["result_checks"] if c["rule"] == COUNT_STAR]
    assert code == 1 and COUNT_STAR in [f["rule"] for f in doc["static_findings"]]
    [line] = lines
    assert line["status"] == "not_verified", line
    assert "wasn't re-confirmed" in line["why"] and "budget of 0" in line["why"], line
    assert "budget" in line["fix"] and "measure again" not in line["fix"], line


def test_budget_out_with_a_declared_key_is_a_warning_not_a_pass(tmp_path, isolated_home,
                                                                monkeypatch, capsys):
    from truequery import cli
    root = shop(tmp_path / "s", keys="contract")
    (root / "q.sql").write_text(LOOKUP, encoding="utf-8")
    monkeypatch.chdir(root)
    low_budget(monkeypatch, 0)
    code = cli.main(["verify", "--query", "q.sql", "--json"])
    doc = json.loads(capsys.readouterr().out)
    [line] = [c for c in doc["result_checks"] if c["rule"] == COUNT_STAR]
    assert code == 0 and line["status"] == "not_verified", line
    assert "declared by a contract wasn't re-confirmed" in line["why"], line
    assert "budget" in line["fix"], line


def test_a_measured_key_out_of_budget_names_the_budget_not_measure_again():
    why, fix = RC.unconfirmed("orders", ("order_no",), {
        "measured_at": "2026-12-01", "measured_rows": 10, "reconfirmed": False},
        "the result checks' budget of 5 extra queries per verify was used up "
        "before this check could run", "shop")
    assert "measure again" not in fix and "budget of 5" in fix, fix


def test_a_measured_key_whose_check_failed_still_says_measure_again():
    why, fix = RC.unconfirmed("orders", ("order_no",), {
        "measured_at": "2026-12-01", "measured_rows": 10, "reconfirmed": False},
        "the check's query failed: no such table", "shop")
    assert fix == "measure again (truequery init --from-db shop --measure)"


# -- the hook -------------------------------------------------------------------------------

@pytest.mark.parametrize("keys", ["none", "contract"])
@pytest.mark.parametrize("sql", [UNQUALIFIED, PARENT_VIEW, CTE_UPPER, NUMBER],
                         ids=["label", "view", "cte", "number"])
def test_the_hook_names_each_at_stop(tmp_path, isolated_home, keys, sql):
    from test_w3_4_hook_stop import session_with
    root = shop(tmp_path / "s", keys=keys)
    (root / "q.sql").write_text(sql, encoding="utf-8")
    assert COUNT_STAR in session_with(root, "q.sql")


@pytest.mark.parametrize("keys", ["none", "contract"])
@pytest.mark.parametrize("sql", [LOOKUP, LINES_VIEW, TEXT], ids=["lookup", "view", "text"])
def test_the_hook_stays_quiet_on_each_lookup(tmp_path, isolated_home, keys, sql):
    from test_w3_4_hook_stop import session_with
    root = shop(tmp_path / "s", keys=keys)
    (root / "q.sql").write_text(sql, encoding="utf-8")
    assert COUNT_STAR not in session_with(root, "q.sql")


# -- offline is unchanged ---------------------------------------------------------------

def test_offline_still_trusts_the_declared_key(tmp_path, isolated_home):
    root = shop(tmp_path / "s", keys="contract")
    (root / "q.sql").write_text(CTE_UPPER, encoding="utf-8")
    code, out, _ = run(root, "detect", "q.sql")
    assert code == 0 and LINE in out, out


# -- S5: the settled record names the declared keys ----------------------------------------

GROUPED = ("SELECT r.rcode, r.kind, r.name, COUNT(*) AS n FROM regions r "
           "GROUP BY r.rcode, r.kind\n")


def test_a_changed_contract_key_brings_the_offline_line_back(tmp_path, isolated_home):
    root = shop(tmp_path / "s")
    contracts(root, {"regions": [["rcode", "kind"]]})
    (root / "q.sql").write_text(GROUPED, encoding="utf-8")
    code, out, err = run(root, "review")
    assert LINE in out, out + err                    # offline: the line
    code, out, err = run(root, "verify", "--query", "q.sql")
    assert code == 0, out + err
    code, out, err = run(root, "review")
    assert LINE not in out, out                      # settled on the data
    # The same file text, another declared key: the data never checked it.
    contracts(root, {"regions": [["rcode"]]})
    code, out, err = run(root, "review")
    assert LINE in out, out


# -- shapes the counts can't run apart: the finding stands, no failed query --------------

@pytest.mark.parametrize("sql, why", [
    ("SELECT c.cust_code, (SELECT COUNT(*) FROM order_lines l LEFT JOIN orders o "
     "ON o.order_no = l.order_no AND o.cust_code = c.cust_code) AS n FROM customers c\n",
     "from outside the join"),
    ("WITH RECURSIVE s(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM s WHERE x < 3) "
     "SELECT COUNT(*) AS n FROM order_lines l LEFT JOIN orders o ON o.order_no = l.order_no\n",
     "recursive"),
], ids=["correlated-on", "recursive-with"])
def test_a_join_that_cant_be_counted_apart_stands(tmp_path, isolated_home, sql, why):
    root = shop(tmp_path / "s", keys="contract")
    code, static, lines, _ = verify(root, sql)
    assert flagged(code, static, lines), (code, static, lines)
    [line] = [x for x in lines if x["status"] == "fail"]
    assert why in line["why"], line["why"]
    record = json.loads((root / ".truequery" / "evidence.jsonl").read_text(
        encoding="utf-8").splitlines()[-1])
    assert record["probes"]["failed"] == 0, record["probes"]
