"""W3-4 fix round 3: the review's smaller items (S1 to S10) that a test
can hold. S7 and S9 are docs only."""

from __future__ import annotations

import json
import sqlite3

from test_w3_4_fix3_count_star import LINE, shop
from test_w3_4_measured_keys import run
from truequery import mcp_server, resultcheck as RC

FANOUT = RC.FANOUT


def text_verify(root, sql, name="q.sql"):
    (root / name).write_text(sql, encoding="utf-8")
    code, out, err = run(root, "verify", "--query", name)
    return code, out + err


# -- S1, S2: advice that can't lead to a false declaration --------------------------

def test_a_measured_key_that_repeats_says_tell_the_user():
    why, fix = RC.unconfirmed("orders", ("order_id",), {
        "measured_at": "2026-12-01", "measured_rows": 10, "rows_now": 11,
        "reconfirmed": False}, "its values repeat now (11 rows, 10 different "
        "values)", "club")
    assert fix.startswith("tell the user")
    assert "contract" not in fix and "measure again" not in fix


def test_a_measured_key_whose_check_couldnt_run_says_measure_again():
    """Only when the check failed: a cap names the cap (fix round 4)."""
    why, fix = RC.unconfirmed("orders", ("order_id",), {
        "measured_at": "2026-12-01", "measured_rows": 10, "reconfirmed": False},
        "the check's query failed: no such table", "club")
    assert fix == "measure again (truequery init --from-db club --measure)"
    why, fix = RC.unconfirmed("orders", ("order_id",), {
        "measured_at": "2026-12-01", "measured_rows": 10, "reconfirmed": False},
        "the 5000 ms time cap was used up before this check could run", "club")
    assert "measure again" not in fix and "time cap" in fix


def test_a_declared_key_whose_check_couldnt_run_has_a_fix_that_helps():
    why, fix = RC.declared_unconfirmed("orders", ("order_id",), RC.CONTRACT,
                                       "the budget was used up")
    assert "if its values repeat" not in fix
    assert "on this query alone" not in fix
    assert fix.startswith("tell the user")


# -- S3: the budget runs out before the key is looked up ------------------------------

def test_budget_out_before_the_lookup_is_not_no_confirmed_key(tmp_path, isolated_home,
                                                               monkeypatch, capsys):
    from truequery import cli
    root = shop(tmp_path / "s", keys="measured")
    (root / "q.sql").write_text(
        "SELECT c.cust_code, COUNT(c.cust_code) AS n FROM customers c "
        "JOIN orders o ON o.cust_code = c.cust_code GROUP BY c.cust_code\n",
        encoding="utf-8")
    monkeypatch.chdir(root)
    init = RC.Runner.__init__

    def no_budget(self, *a, **k):
        k["max_probes"] = 0
        init(self, *a, **k)
    monkeypatch.setattr(RC.Runner, "__init__", no_budget)
    code = cli.main(["verify", "--query", "q.sql", "--json"])
    doc = json.loads(capsys.readouterr().out)
    lines = [c for c in doc["result_checks"] if c["rule"] == FANOUT
             and (c["metrics"].get("table") == "customers")]
    assert lines, doc["result_checks"]
    assert all("no confirmed key" not in c["why"] for c in lines), lines
    assert all(c["status"] != "pass" for c in lines), lines
    assert code == 0


# -- S5: review after verify --------------------------------------------------------

def test_review_drops_the_offline_line_for_a_file_verify_settled(tmp_path, isolated_home):
    """A group-by finding a declared key kept quiet offline, which verify
    then checks on the data (the split leaves COUNT(*) out of this)."""
    from test_w3_4_declared_static import declared, shades
    root = declared(tmp_path, "none")
    shades(root)
    code, out, err = run(root, "review")
    assert LINE in out, out + err                    # offline: the line
    code, out, err = run(root, "verify", "--query", "grouped.sql")
    assert code == 0, out + err
    code, out, err = run(root, "review")
    assert "sql/group-by-bare-column on grouped.sql" not in out, out
    text = (root / "grouped.sql").read_text(encoding="utf-8")
    (root / "grouped.sql").write_text(text.replace("COUNT(*)", "COUNT(h.id)"),
                                      encoding="utf-8")
    code, out, err = run(root, "review")
    assert "sql/group-by-bare-column on grouped.sql" in out, out   # changed: back


# -- S6: MCP's first line points at Not verified ------------------------------------

def test_mcp_first_line_points_at_not_verified():
    out = ("TrueQuery receipt\nChecked      q.sql: static checks (no findings)\n"
           "Result       q.sql on shop (sqlite): rows returned (3 rows)\n"
           "Found        no result findings by the checks that ran\n"
           "Not verified result/join-fanout on orders: the key orders (id) "
           "measured on 2026-12-01 over 10 rows wasn't re-confirmed\n")
    first, _ = mcp_server._database_status("truequery_verify_query", 0, out, "")
    assert "Not verified" in first


# -- S8: wording ----------------------------------------------------------------------

def test_the_checked_line_counts_a_raised_static_finding(tmp_path, isolated_home):
    from test_w3_4_declared_static import declared, shades
    root = declared(tmp_path, "none")
    shades(root, repeat=True)
    code, out, err = run(root, "verify", "--query", "grouped.sql")
    assert code == 1, out + err
    [checked] = [ln for ln in out.splitlines() if ln.startswith("Checked ")]
    assert "static checks (no findings)" not in checked, out


def test_keys_used_never_calls_a_key_that_doesnt_hold_confirmed(tmp_path, isolated_home):
    from test_w3_4_declared_static import declared, shades
    root = declared(tmp_path, "none")
    shades(root, repeat=True)
    code, out, err = run(root, "verify", "--query", "grouped.sql")
    assert code == 1, out + err
    for ln in out.splitlines():
        if ln.startswith("Keys used") and "shades (code)" in ln:
            assert "doesn't hold on the data" in ln, ln


def test_one_bracket_on_an_avg_with_a_dbt_key_that_repeats(tmp_path, isolated_home):
    import duckdb
    from test_dbt_manifest import planted
    root = planted(tmp_path)
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    con.execute("INSERT INTO orders SELECT * FROM orders WHERE order_id = 1")
    con.close()
    code, out = text_verify(
        root, "SELECT o.order_id, AVG(o.amount) AS a FROM orders o "
        "JOIN order_items i ON i.order_id = o.order_id GROUP BY o.order_id\n")
    lines = [ln for ln in out.splitlines() if "doesn't hold on the data" in ln]
    assert lines, out
    assert all(") (the key" not in ln for ln in lines), out


# -- S10: grouped by another key than the one counted ---------------------------------

def test_a_count_grouped_by_another_key_passes(tmp_path, isolated_home):
    root = shop(tmp_path / "s", keys="contract")
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\ntable: orders\ngrain: one row per order\n"
        "keys: [[order_no], [amount]]\n", encoding="utf-8")
    con = sqlite3.connect(root / "shop.sqlite")
    con.execute("CREATE TABLE items (order_no TEXT, sku TEXT)")
    con.executemany("INSERT INTO items VALUES (?, ?)",
                    [(f"O{i:03d}", s) for i in range(1, 41) for s in ("a", "b")])
    con.commit()
    con.close()
    by_amount = ("SELECT o.amount, COUNT(o.order_no) AS lines FROM orders o "
                 "JOIN items i ON i.order_no = o.order_no GROUP BY o.amount\n")
    by_order = by_amount.replace("o.amount", "o.order_no")
    for sql in (by_order, by_amount):
        code, out = text_verify(root, sql)
        assert code == 0, out
        assert "Found        no result findings" in out, out
    assert "amount is also a key of orders" in out
    assert "orders (amount): a confirmed contract, re-confirmed" in out


def test_a_count_grouped_by_a_key_that_repeats_stays_a_finding(tmp_path, isolated_home):
    root = shop(tmp_path / "s", keys="contract")
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\ntable: orders\ngrain: one row per order\n"
        "keys: [[order_no], [region]]\n", encoding="utf-8")
    con = sqlite3.connect(root / "shop.sqlite")
    con.execute("ALTER TABLE orders ADD COLUMN region TEXT")
    con.execute("UPDATE orders SET region = 'x'")   # every row, on purpose
    con.execute("CREATE TABLE items (order_no TEXT, sku TEXT)")
    con.executemany("INSERT INTO items VALUES (?, ?)",
                    [(f"O{i:03d}", s) for i in range(1, 41) for s in ("a", "b")])
    con.commit()
    con.close()
    code, out = text_verify(root, "SELECT o.region, COUNT(o.order_no) AS lines "
                            "FROM orders o JOIN items i ON i.order_no = o.order_no "
                            "GROUP BY o.region\n")
    assert code == 1, out
    assert "also a key" not in out
