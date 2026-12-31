"""W3-4 round 5, the split (owner, 2026-12-28): no count-star pass.

In `verify --query` and the hook, `sql/count-star-after-left-join` is the
static rule as W2-7 ships it, whatever keys exist: no counting query, no
pass line, no declared or measured clear. The static rule trusts the keys
it reads offline (a contract, schema YAML, the dbt manifest), so the
finding is raised exactly when `detect` raises it; a key in the database
or one measured by `init --from-db --measure` doesn't touch it. When a
declared key alone keeps it quiet, `verify --query` says so in the offline
line ("cleared by a declared key, not checked against the data"), and the
receipt keeps saying it (a check on the data never settles it now).

The shapes are review rounds 2 and 3's probes, on a generic shop written
for these tests. The data check they broke is W3-4b (local tag
`w3-4b-start`).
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

HEAD = ("SELECT c.region_code, MAX({a}.name) AS region, COUNT(*) AS customers "
        "FROM customers c LEFT JOIN {j} GROUP BY c.region_code\n")
PER_CUSTOMER = "SELECT c.cust_code, COUNT(*) AS order_count\nFROM {t} c LEFT JOIN orders o ON o.cust_code = c.cust_code{w}\nGROUP BY c.cust_code\n"
SHAPES = {
    # review round 2
    "unqualified": HEAD.format(a="r", j="regions r ON r.rcode = label"),
    "unqualified-upper": HEAD.format(a="r", j="regions r ON r.rcode = UPPER(label)"),
    "lookup": HEAD.format(a="r", j="regions r ON r.rcode = c.region_code"),
    "lookup-unqualified-kept": HEAD.format(a="r", j="regions r ON r.rcode = region_code"),
    "cte-upper": ("WITH rr AS (SELECT UPPER(rcode) AS rcode, name FROM regions) "
                  + HEAD.format(a="rr", j="rr ON rr.rcode = c.region_code")),
    "cte-plain": ("WITH rr AS (SELECT rcode, name FROM regions) "
                  + HEAD.format(a="rr", j="rr ON rr.rcode = c.region_code")),
    "number": ("SELECT c.n, MAX(r.name) AS region, COUNT(*) AS customers FROM customers c "
               "LEFT JOIN regions r ON r.rcode = c.n GROUP BY c.n\n"),
    "text": ("SELECT c.n, MAX(r.name) AS region, COUNT(*) AS customers FROM customers c "
             "LEFT JOIN regions r ON r.rcode = c.ncode GROUP BY c.n\n"),
    "parent": PER_CUSTOMER.format(t="customers", w=""),
    "parent-view": PER_CUSTOMER.format(t="v_customers", w=""),
    "lines": ("SELECT o.cust_code, COUNT(*) AS line_count FROM order_lines l "
              "LEFT JOIN orders o ON o.order_no = l.order_no GROUP BY o.cust_code\n"),
    "lines-view": ("SELECT o.cust_code, COUNT(*) AS line_count FROM v_lines l "
                   "LEFT JOIN orders o ON o.order_no = l.order_no GROUP BY o.cust_code\n"),
    "full": ("SELECT COUNT(*) AS n FROM customers c FULL JOIN regions r "
             "ON r.rcode = c.region_code\n"),
    # review round 3
    "dup1": PER_CUSTOMER.format(t="customers_dirty", w=""),
    "scd-sub": PER_CUSTOMER.format(t="customers_hist", w=(
        "\nWHERE c.version = (SELECT MAX(x.version) FROM customers_hist x "
        "WHERE x.cust_code = c.cust_code)")),
    "scd-in": PER_CUSTOMER.format(t="customers_hist", w=(
        "\nWHERE c.version IN (SELECT MAX(version) FROM customers_hist)")),
    "scd-unq": PER_CUSTOMER.format(t="customers_hist", w="\nWHERE version = 2"),
    "scd-on": PER_CUSTOMER.format(t="customers_hist", w="").replace(
        "o.cust_code = c.cust_code", "o.cust_code = c.cust_code AND c.version = 2"),
    "scd-or": PER_CUSTOMER.format(t="customers_hist", w=(
        "\nWHERE c.version = 2 OR o.amount > 100000")),
    "acc": ("SELECT c.cust_code, COUNT(*) AS n FROM customers c "
            "JOIN accounts a ON a.cust_code = c.cust_code "
            "LEFT JOIN orders o ON o.cust_code = c.cust_code GROUP BY c.cust_code\n"),
}
KEYS = {"regions": [["rcode"]], "orders": [["order_no"], ["cust_code"]],
        "order_lines": [["line_no"]]}
SOURCES = ["none", "database", "contract", "dbt", "measured"]


def shop(root: Path, keys: str) -> Path:
    """A shop where customers has no key anywhere; `keys` says where the
    other tables' keys are: none, database, contract, dbt (schema YAML) or
    measured."""
    root.mkdir(parents=True)
    con = sqlite3.connect(root / "shop.sqlite")
    pk, uq = (" PRIMARY KEY", " UNIQUE") if keys == "database" else ("", "")
    con.execute(f"CREATE TABLE regions (rcode TEXT{pk}, label TEXT, name TEXT)")
    con.execute("CREATE TABLE customers (cust_code TEXT, region_code TEXT, n INTEGER, "
                "ncode TEXT)")
    con.execute("CREATE TABLE customers_dirty (cust_code TEXT, region_code TEXT)")
    con.execute("CREATE TABLE customers_hist (cust_code TEXT, version INTEGER)")
    con.execute("CREATE TABLE accounts (acc TEXT, cust_code TEXT)")
    con.execute(f"CREATE TABLE orders (order_no TEXT{pk}, cust_code TEXT{uq}, amount REAL)")
    con.execute(f"CREATE TABLE order_lines (line_no INTEGER{pk}, order_no TEXT)")
    con.execute("CREATE VIEW v_customers AS SELECT * FROM customers")
    con.execute("CREATE VIEW v_lines AS SELECT * FROM order_lines")
    regions = [(f"{p}{i:02d}", f"{p}{i:02d}" if p == "R" and i in (2, 3) else f"l{p}{i}",
                f"region {p}{i}") for p in ("R", "r") for i in range(1, 16)]
    regions += [(c, f"l{c}", f"region {c}") for c in ("1", "01", "2", "3")]
    con.executemany("INSERT INTO regions VALUES (?, ?, ?)", regions)
    customers = [(f"C{i:03d}", f"R{1 + i % 15:02d}", 1 + i % 3, str(1 + i % 3))
                 for i in range(1, 101)]
    con.executemany("INSERT INTO customers VALUES (?, ?, ?, ?)", customers)
    con.executemany("INSERT INTO customers_dirty VALUES (?, ?)",
                    [c[:2] for c in customers] + [customers[0][:2]])
    con.executemany("INSERT INTO customers_hist VALUES (?, ?)",
                    [(c[0], v) for c in customers for v in (1, 2)])
    con.executemany("INSERT INTO accounts VALUES (?, ?)",
                    [(f"A{i}{k}", c[0]) for i, c in enumerate(customers) for k in (1, 2)])
    con.executemany("INSERT INTO orders VALUES (?, ?, ?)",
                    [(f"O{i:03d}", f"C{i:03d}", 10.0 + i) for i in range(1, 61)])
    con.executemany("INSERT INTO order_lines VALUES (?, ?)",
                    [(i, f"O{1 + (i - 1) // 3:03d}") for i in range(1, 151)])
    con.commit()
    con.close()
    (root / "DATA.md").write_text(
        "# Data\n\n```tq-config\ndefault_connection: shop\nconnections:\n"
        "  shop: {kind: sqlite, path: shop.sqlite}\n```\n", encoding="utf-8")
    if keys == "contract":
        (root / "contracts").mkdir()
        for table, ks in KEYS.items():
            listed = ", ".join("[" + ", ".join(k) + "]" for k in ks)
            (root / "contracts" / f"{table}.yaml").write_text(
                f"version: 2\ndataset: {table}\ntable: {table}\n"
                f"grain: one row per {ks[0][0]}\nkeys: [{listed}]\n", encoding="utf-8")
    if keys == "dbt":
        (root / "dbt_project.yml").write_text("name: s\nversion: '1'\n", encoding="utf-8")
        (root / "models").mkdir()
        models = "".join(
            f"  - name: {table}\n    columns:\n"
            + "".join(f"      - name: {k[0]}\n        tests: [unique]\n" for k in ks)
            for table, ks in KEYS.items())
        (root / "models" / "schema.yml").write_text("version: 2\nmodels:\n" + models,
                                                     encoding="utf-8")
    if keys == "measured":
        code, out, err = run(root, "init", "--from-db", "shop", "--measure")
        assert code == 0, out + err
        shutil.rmtree(root / "contracts", ignore_errors=True)
    (root / "q").mkdir()
    for name, sql in SHAPES.items():
        (root / "q" / f"{name}.sql").write_text(sql, encoding="utf-8")
    return root


def detect_flags(root: Path, rel: str) -> bool:
    code, out, err = run(root, "detect", rel, "--json")
    doc = json.loads(out)
    found = doc["findings"] if isinstance(doc, dict) else doc
    return any(f["rule"] == COUNT_STAR for f in found)


def verify(root: Path, rel: str):
    code, out, err = run(root, "verify", "--query", rel, "--json")
    assert out.strip().startswith("{"), out + err
    return code, json.loads(out)


def counting_queries(root: Path) -> list:
    """The count-star purposes in the last evidence record (none now)."""
    lines = (root / ".truequery" / "evidence.jsonl").read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[-1])
    return [q for q in record.get("queries", [])
            if str(q.get("purpose", "")).startswith(COUNT_STAR)]


# -- verify --query: the static rule, as W2-7 ships it ------------------------------------

@pytest.mark.parametrize("keys", SOURCES)
def test_verify_gives_the_static_count_star_result_under_every_key_source(
        tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    for name in SHAPES:
        rel = f"q/{name}.sql"
        offline = detect_flags(root, rel)
        code, doc = verify(root, rel)
        static = [f["rule"] for f in doc["static_findings"]]
        assert (COUNT_STAR in static) == offline, (keys, name, static)
        assert not [c for c in doc["result_checks"] if c["rule"] == COUNT_STAR], \
            (keys, name, doc["result_checks"])
        assert not counting_queries(root), (keys, name)
        if offline:
            assert code == 1, (keys, name, code)


@pytest.mark.parametrize("keys", ["none", "database", "measured"])
def test_no_offline_key_every_shape_is_flagged(tmp_path, isolated_home, keys):
    """A database key and a measured key are no clear: every shape, the
    lookups included (q775's case), stays a finding (exit 1)."""
    root = shop(tmp_path / "s", keys)
    for name in SHAPES:
        code, doc = verify(root, f"q/{name}.sql")
        assert code == 1 and COUNT_STAR in [f["rule"] for f in doc["static_findings"]], \
            (keys, name)


@pytest.mark.parametrize("keys", ["contract", "dbt"])
def test_a_declared_key_is_trusted_as_offline_and_verify_says_so(tmp_path, isolated_home,
                                                                 keys):
    root = shop(tmp_path / "s", keys)
    (root / "q.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql")
    assert code == 0, out + err
    assert LINE in out and COUNT_STAR in out, out
    assert "checked on the data" not in out and "re-confirmed" not in out, out


@pytest.mark.parametrize("keys", ["contract", "dbt"])
def test_shapes_the_offline_rule_flags_stay_flagged_with_a_declared_key(
        tmp_path, isolated_home, keys):
    """Keys that cover none of the ON's columns clear nothing: as on W2-7."""
    root = shop(tmp_path / "s", keys)
    for name in ("unqualified", "unqualified-upper", "number", "dup1", "scd-sub",
                 "scd-unq", "scd-on", "acc", "full"):
        code, doc = verify(root, f"q/{name}.sql")
        if detect_flags(root, f"q/{name}.sql"):
            assert code == 1, (keys, name)


def test_review_keeps_the_offline_line_after_verify(tmp_path, isolated_home):
    """No check on the data settles a count-star now, so the receipt keeps
    the line once verify has run (S5 applies to the rules it still checks)."""
    root = shop(tmp_path / "s", "contract")
    (root / "q.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql")
    assert code == 0, out + err
    code, out, err = run(root, "review")
    assert LINE in out, out + err


def test_the_count_star_data_path_is_gone():
    for name in ("count_star_on_data", "check_count_star", "check_declared_count_star",
                 "JoinCount"):
        assert not hasattr(RC, name), name


# -- the hook ---------------------------------------------------------------------------

@pytest.mark.parametrize("keys", SOURCES)
@pytest.mark.parametrize("name", ["lookup", "parent", "dup1", "scd-sub", "cte-upper"])
def test_stop_names_count_star_exactly_when_the_static_rule_does(tmp_path, isolated_home,
                                                                  keys, name):
    from test_w3_4_hook_stop import session_with
    root = shop(tmp_path / "s", keys)
    (root / "w.sql").write_text(SHAPES[name], encoding="utf-8")
    offline = detect_flags(root, "w.sql")
    out = session_with(root, "w.sql")
    # The finding, in brackets; a declared clear is a warning line (round 6).
    assert (f"[{COUNT_STAR}]" in out) == offline, (keys, name, out)
    assert "checked on the data" not in out, out
    session = json.loads((root / ".truequery" / "session.json").read_text(encoding="utf-8"))
    entry = (session.get("result_checks") or {}).get("w.sql") or {}
    assert "count_star_settled" not in entry, entry
    assert not [s for s in entry.get("declared_settled") or [] if s.startswith(COUNT_STAR)]


# -- kept from fix round 4 (not about the removed path) ------------------------------------

def low_budget(monkeypatch, n):
    init = RC.Runner.__init__

    def capped(self, *a, **k):
        k["max_probes"] = n
        init(self, *a, **k)
    monkeypatch.setattr(RC.Runner, "__init__", capped)


@pytest.mark.parametrize("keys", ["none", "measured"])
def test_budget_out_the_count_star_finding_still_stands(tmp_path, isolated_home,
                                                        monkeypatch, capsys, keys):
    """Nothing about COUNT(*) is silent when the budget is 0: the static
    finding stands (exit 1); there is no line that a key could clear."""
    from truequery import cli
    root = shop(tmp_path / "s", keys)
    monkeypatch.chdir(root)
    low_budget(monkeypatch, 0)
    code = cli.main(["verify", "--query", "q/lookup.sql", "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert code == 1 and COUNT_STAR in [f["rule"] for f in doc["static_findings"]]
    assert not [c for c in doc["result_checks"] if c["rule"] == COUNT_STAR]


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


def test_offline_still_trusts_the_declared_key(tmp_path, isolated_home):
    root = shop(tmp_path / "s", "contract")
    code, out, _ = run(root, "detect", "q/cte-upper.sql")
    assert code == 0 and LINE in out, out


GROUPED = ("SELECT r.rcode, r.label, r.name, COUNT(*) AS n FROM regions r "
           "GROUP BY r.rcode, r.label\n")


def test_a_changed_contract_key_brings_the_offline_line_back(tmp_path, isolated_home):
    """S5: the settled record names the declared keys it was checked with."""
    root = shop(tmp_path / "s", "none")
    (root / "contracts").mkdir()
    def regions_key(cols):
        (root / "contracts" / "regions.yaml").write_text(
            "version: 2\ndataset: regions\ntable: regions\n"
            f"grain: one row per {cols[0]}\nkeys: [[{', '.join(cols)}]]\n",
            encoding="utf-8")
    regions_key(["rcode", "label"])
    (root / "g.sql").write_text(GROUPED, encoding="utf-8")
    code, out, err = run(root, "review", "g.sql")
    assert LINE in out, out + err                    # offline: the line
    code, out, err = run(root, "verify", "--query", "g.sql")
    assert code == 0, out + err
    code, out, err = run(root, "review", "g.sql")
    assert LINE not in out, out                      # settled on the data
    regions_key(["rcode"])                           # the same text, another key
    code, out, err = run(root, "review", "g.sql")
    assert LINE in out, out
