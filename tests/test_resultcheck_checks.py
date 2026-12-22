"""verify --query result checks on the fixture shop (SQLite and DuckDB):
fan-out, outer joins, not-applicable shapes, empty results, all-NULL
columns, grain, caps, refusals, no pii value anywhere, and other values only in
stdout's result table."""

from __future__ import annotations

import json

import pytest

from resultcheck_shop import S, by_rule, make_shop, run_cli, verify_json

pytest.importorskip("duckdb")
EXP = S.expected()
FANOUT_SQL = ("SELECT SUM(o.amount) AS revenue FROM orders o "
              "JOIN order_items i ON i.order_id = o.id WHERE o.status = 'paid'")


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    return make_shop(tmp_path_factory.mktemp("rcshop"))


@pytest.fixture(params=["duck", "lite"])
def conn(request):
    return request.param


def q(sql, monkeypatch, shop, conn, *extra):
    return verify_json(["--sql", sql, "--connection", conn, *extra],
                       monkeypatch, shop)


def test_fanout_fires(monkeypatch, shop, conn):
    code, doc, _ = q(FANOUT_SQL, monkeypatch, shop, conn)
    assert code == 1
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail"
    assert f["metrics"]["joined_rows"] == 7 and f["metrics"]["distinct_keys"] == 4
    assert "pre-aggregate" in f["fix"] or "EXISTS" in f["fix"]
    # the true answer and the inflated one, from the seed
    assert EXP["paid_revenue_cents_if_fanned_out_by_items"] == 45_800
    assert EXP["paid_revenue_cents"] == 23_800


@pytest.mark.parametrize("agg,effect", [
    ("SUM(o.amount)", "SUM over orders counts some orders more than once"),
    ("AVG(o.amount)", "AVG over orders is weighted toward the repeated rows"),
    ("COUNT(o.id)", "COUNT over orders counts some orders more than once"),
    ("SUM(o.amount) AS s, COUNT(o.id)",
     "SUM and COUNT over orders count some orders more than once"),
])
def test_fanout_states_only_what_was_measured(monkeypatch, shop, conn, agg,
                                              effect):
    sql = (f"SELECT {agg} AS v FROM orders o JOIN order_items i "
           "ON i.order_id = o.id WHERE o.status = 'paid'")
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail"
    assert f["why"] == ("orders rows repeat after the join: 7 joined rows for "
                        "4 distinct orders (id), so they are counted 1.75 "
                        "times each on average; " + effect)
    assert f["metrics"]["rows_per_key"] == 1.75
    assert "inflation" not in f["metrics"]
    # 1.75 is the row ratio, not the size of the error (SUM is 1.92x here)
    for text in (f["why"], f["fix"]):
        assert "too big" not in text and "x too" not in text


def test_fanout_count_fix_hint(monkeypatch, shop, conn):
    sql = ("SELECT i.sku, COUNT(o.id) AS n FROM orders o JOIN order_items i "
           "ON i.order_id = o.id GROUP BY i.sku")
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    # each (sku, order) pair is one row: no order counted twice per sku
    assert f["status"] == "pass"
    sql = ("SELECT o.user_id, COUNT(o.id) AS n FROM orders o JOIN order_items i "
           "ON i.order_id = o.id GROUP BY o.user_id")
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail" and "COUNT(DISTINCT o.id)" in f["fix"]


def test_fixed_query_passes(monkeypatch, shop, conn):
    sql = ("SELECT SUM(o.amount) AS revenue FROM orders o WHERE o.status = 'paid' "
           "AND EXISTS (SELECT 1 FROM order_items i WHERE i.order_id = o.id)")
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    assert code == 0
    assert by_rule(doc, "result/join-fanout")[0]["status"] == "not_applicable"
    sql = ("WITH items AS (SELECT order_id, COUNT(*) AS n FROM order_items "
           "GROUP BY order_id) SELECT SUM(o.amount) AS revenue, SUM(it.n) AS items "
           "FROM orders o JOIN items it ON it.order_id = o.id WHERE o.status = 'paid'")
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    fs = {f["metrics"].get("table"): f["status"]
          for f in by_rule(doc, "result/join-fanout")}
    assert fs == {"orders": "pass", "it": "not_applicable"}


@pytest.mark.parametrize("agg", [
    # orders is the lookup here: each item row meets one order, so an
    # order repeating once per item is the join's shape, and these count
    # item rows (a condition on o decides; it isn't added up)
    "COUNT(CASE WHEN o.status = 'paid' THEN 1 END)",
    "SUM(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END)",
    "SUM(o.status = 'paid')",
    "100.0 * COUNT(CASE WHEN o.status = 'paid' THEN 1 END) / COUNT(*)",
])
def test_fanout_quiet_when_lookup_only_decides(monkeypatch, shop, conn, agg):
    sql = (f"SELECT {agg} AS v FROM order_items i "
           "JOIN orders o ON o.id = i.order_id")
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    fs = by_rule(doc, "result/join-fanout")
    assert [f["status"] for f in fs] == ["not_applicable"], fs
    assert "orders rows repeat" not in fs[0]["why"]


@pytest.mark.parametrize("agg", [
    "SUM(CASE WHEN o.status = 'paid' THEN o.amount END)",
    "SUM(CASE WHEN i.qty > 0 THEN o.amount ELSE 0 END)",
    "COUNT(CASE WHEN o.status = 'paid' THEN o.id END)",
])
def test_fanout_still_fires_when_lookup_value_is_added(monkeypatch, shop, conn,
                                                       agg):
    sql = (f"SELECT {agg} AS v FROM orders o "
           "JOIN order_items i ON i.order_id = o.id")
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail", f
    assert f["metrics"]["joined_rows"] > f["metrics"]["distinct_keys"]


@pytest.mark.parametrize("sql", [
    "SELECT u.id, COUNT(o.id) AS n FROM users u LEFT JOIN orders o "
    "ON o.user_id = u.id GROUP BY u.id",
    "SELECT u.id, SUM(o.amount) AS s FROM users u LEFT JOIN orders o "
    "ON o.user_id = u.id GROUP BY u.id",
    "SELECT SUM(o.amount) AS s FROM users u LEFT JOIN orders o ON o.user_id = u.id",
])
def test_outer_join_quiet(monkeypatch, shop, conn, sql):
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "pass", f


@pytest.mark.parametrize("kind", ["RIGHT", "FULL"])
def test_right_full_quiet_duckdb(monkeypatch, shop, kind):
    sql = (f"SELECT u.id, COUNT(o.id) AS n FROM orders o {kind} JOIN users u "
           "ON o.user_id = u.id GROUP BY u.id")
    _, doc, _ = q(sql, monkeypatch, shop, "duck")
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "pass", f


@pytest.mark.parametrize("sql,reason", [
    ("SELECT u.id, COUNT(r.page) AS n FROM users u JOIN raw_clicks r "
     "ON r.user_id = u.id GROUP BY u.id", "no confirmed key for raw_clicks"),
    # A window over a whole partition is measured now
    # (tests/test_fanout_widen.py); a running one isn't.
    ("SELECT o.id, SUM(o.amount) OVER (PARTITION BY o.user_id ORDER BY o.id) "
     "AS s FROM orders o JOIN order_items i ON i.order_id = o.id",
     "a running or framed window aggregate"),
    ("SELECT COUNT(DISTINCT o.id) AS n FROM orders o JOIN order_items i "
     "ON i.order_id = o.id",
     "its only aggregates are DISTINCT ones, which repeated rows don't change"),
    # Set-operation branches are checked now (tests/test_fanout_widen.py);
    # here no branch has an aggregate.
    ("SELECT o.id FROM orders o JOIN order_items i ON i.order_id = o.id UNION "
     "SELECT id FROM users", "no SELECT in it (set-operation branch, CTE or "
     "derived table) has both a join and an aggregate"),
    ("SELECT u.id, (SELECT COUNT(*) FROM orders o WHERE o.user_id = u.id) AS n, "
     "SUM(i.qty) AS q FROM users u JOIN order_items i ON 1 = 1 GROUP BY u.id",
     "subquery in the SELECT list"),
    ("SELECT SUM(o.amount * i.qty) AS s FROM orders o JOIN order_items i "
     "ON i.order_id = o.id", "spans tables"),
    ("SELECT SUM(amount) AS s FROM orders o JOIN order_items i ON i.order_id = o.id",
     "amount in an aggregate isn't qualified with its table "
     "(write o.amount or i.amount)"),
])
def test_not_applicable_shapes(monkeypatch, shop, conn, sql, reason):
    _, doc, _ = q(sql, monkeypatch, shop, conn)
    fs = by_rule(doc, "result/join-fanout")
    assert [f["status"] for f in fs] == ["not_applicable"], fs
    assert reason in fs[0]["why"]
    # the receipt prints "Not checked  <rule> on <x>: <why>"
    assert not fs[0]["why"].lower().startswith("not checked")


def test_contract_key_makes_raw_clicks_checkable(tmp_path, monkeypatch):
    shop = make_shop(tmp_path, duck=False, default="lite")
    (shop / "contracts").mkdir()
    (shop / "contracts" / "raw_clicks.yaml").write_text(
        "version: 2\ndataset: raw_clicks\ntable: raw_clicks\nkeys: [[user_id, page, ts]]\n"
        "grain: one row per click\ncolumns:\n  user_id: {type: integer}\n"
        "  page: {type: string}\n  ts: {type: string}\n", encoding="utf-8")
    code, out, err = run_cli(["contract", "validate"], monkeypatch, shop)
    assert code == 0, out + err
    sql = ("SELECT u.id, COUNT(r.page) AS n FROM users u JOIN raw_clicks r "
           "ON r.user_id = u.id GROUP BY u.id")
    _, doc, _ = q(sql, monkeypatch, shop, "lite")
    (f,) = by_rule(doc, "result/join-fanout")
    # with a key the check runs; the seed repeats one click, so the
    # declared key isn't unique in the data and that row counts twice
    assert f["status"] == "fail" and f["metrics"]["key"] == ["user_id", "page", "ts"]
    assert f["metrics"]["joined_rows"] == 3 and f["metrics"]["distinct_keys"] == 2


def test_empty_result(monkeypatch, shop, conn):
    grouped = ("SELECT status, COUNT(*) AS n FROM orders WHERE status = 'refunded' "
               "GROUP BY status")
    code, doc, _ = q(grouped, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/empty-result")
    assert code == 1 and f["status"] == "fail"
    assert f["metrics"]["tables_with_rows"] == ["orders"]
    # 0.3.1: a plain SELECT … WHERE is checked by default.
    plain = "SELECT id FROM orders WHERE status = 'refunded'"
    code, doc, _ = q(plain, monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/empty-result")
    assert code == 1 and f["status"] == "fail"
    assert "WHERE `status = 'refunded'` matches 0 of" in f["why"]
    code, doc, _ = q(plain, monkeypatch, shop, conn, "--expect-rows")
    assert code == 1 and by_rule(doc, "result/empty-result")[0]["status"] == "fail"
    code, doc, _ = q(plain, monkeypatch, shop, conn, "--allow-empty")
    f = by_rule(doc, "result/empty-result")[0]
    assert f["status"] == "not_applicable" and "--allow-empty" in f["why"]
    scalar = "SELECT COUNT(*) AS n FROM orders WHERE status = 'refunded'"
    _, doc, _ = q(scalar, monkeypatch, shop, conn)
    f = by_rule(doc, "result/empty-result")[0]
    assert f["status"] == "fail" and f["why"].startswith("the total covers no rows")


def test_all_null(monkeypatch, shop, conn):
    code, doc, _ = q("SELECT id, discount_code FROM orders", monkeypatch, shop, conn)
    (f,) = by_rule(doc, "result/all-null-column")
    assert code == 1 and f["status"] == "fail" and f["metrics"]["columns"] == ["discount_code"]
    _, doc, _ = q("SELECT SUM(amount) AS s FROM orders WHERE status = 'refunded'",
                  monkeypatch, shop, conn)
    assert by_rule(doc, "result/all-null-column")[0]["status"] == "fail"


def test_grain(monkeypatch, shop, conn):
    code, doc, _ = q("SELECT user_id, amount FROM orders", monkeypatch, shop, conn,
                     "--grain", "user_id")
    (f,) = by_rule(doc, "result/duplicate-output-grain")
    assert code == 1 and f["status"] == "fail" and f["metrics"]["duplicate_tuples"] == 2
    code, doc, _ = q("SELECT user_id, SUM(amount) AS s FROM orders GROUP BY user_id",
                     monkeypatch, shop, conn, "--grain", "user_id")
    assert code == 0
    assert by_rule(doc, "result/duplicate-output-grain")[0]["status"] == "pass"
    _, doc, _ = q("SELECT amount FROM orders", monkeypatch, shop, conn,
                  "--grain", "user_id")
    assert by_rule(doc, "result/duplicate-output-grain")[0]["status"] == "not_verified"


def test_caps_row_cap_and_truncated_grain(tmp_path, monkeypatch):
    shop = make_shop(tmp_path, extra="verify_query: {max_rows: 2}\n")
    code, doc, _ = verify_json(["--sql", "SELECT user_id, discount_code FROM orders",
                                "--grain", "user_id"], monkeypatch, shop)
    assert doc["row_count"] == 2 and doc["evidence_record"]["truncated"] is True
    (g,) = by_rule(doc, "result/duplicate-output-grain")
    # checked over the whole query through GROUP BY … HAVING, not the 2 rows
    assert g["status"] == "fail" and g["metrics"]["duplicate_tuples"] == 2
    (n,) = by_rule(doc, "result/all-null-column")
    assert "in the first 2 rows" in n["why"]


def test_timeout(tmp_path, monkeypatch):
    shop = make_shop(tmp_path, extra="verify_query: {timeout_ms: 200}\n")
    code, out, err = run_cli(["verify", "--sql",
                              "SELECT count(*) FROM range(1000000000000) a"],
                             monkeypatch, shop)
    assert code == 3 and "200 ms" in err


def test_bad_caps(tmp_path, monkeypatch):
    shop = make_shop(tmp_path, duck=False, extra="verify_query: {max_rows: 0}\n")
    code, _, err = run_cli(["verify", "--sql", "SELECT 1"], monkeypatch, shop)
    assert code == 2 and "max_rows" in err


def test_refusals(tmp_path, monkeypatch, shop):
    code, _, err = run_cli(["verify", "--sql", "DELETE FROM orders"], monkeypatch, shop)
    assert code == 2 and "not run" in err
    (shop / "j.sql").write_text("SELECT * FROM {{ ref('orders') }}", encoding="utf-8")
    code, _, err = run_cli(["verify", "--query", "j.sql"], monkeypatch, shop)
    assert code == 2 and "dbt compile" in err and "target/compiled/" in err
    # Postgres is read now: without its DSN the connection can't open (3)
    monkeypatch.delenv("TRUEQUERY_TEST_PG", raising=False)
    code, _, err = run_cli(["verify", "--sql", "SELECT 1", "--connection", "pg"],
                           monkeypatch, shop)
    assert code == 3 and "TRUEQUERY_TEST_PG isn't set" in err
    bare = tmp_path / "bare"
    bare.mkdir()
    code, _, err = run_cli(["verify", "--sql", "SELECT 1"], monkeypatch, bare)
    assert code == 2 and "default_connection" in err
    code, _, err = run_cli(["verify", "--sql", "SELECT nope FROM orders"],
                           monkeypatch, shop)
    assert code == 3 and "couldn't run" in err


def test_static_findings_included(monkeypatch, shop):
    code, doc, _ = q("SELECT o.user_id FROM orders o, users u WHERE o.amount > 0",
                     monkeypatch, shop, "duck")
    assert code == 1
    assert any(f["rule"] == "sql/accidental-cross-join" for f in doc["static_findings"])


PII_VALUES = [u[1] for u in S.USERS] + [u[3] for u in S.USERS]


def test_no_data_values_anywhere(tmp_path, monkeypatch):
    shop = make_shop(tmp_path)
    (shop / "contracts").mkdir()
    (shop / "contracts" / "users.yaml").write_text(
        "version: 2\ndataset: users\ntable: users\nkeys: [id]\ngrain: one row per user\n"
        "columns:\n  id: {type: integer}\n  name: {type: string, pii: true}\n"
        "  country: {type: string}\n  signup_local: {type: string, pii: true}\n"
        "  active: {type: integer}\n", encoding="utf-8")
    outputs = []
    for argv in (["--sql", "SELECT CAST(name AS INTEGER) AS n FROM users"],
                 ["--sql", "SELECT name, signup_local, NULL AS x FROM users",
                  "--grain", "name"],
                 ["--sql", "SELECT name FROM users WHERE name = 'nobody' "
                  "GROUP BY name", "--dataset", "users"],
                 ["--sql", "SELECT u.name, SUM(o.amount) AS s FROM users u JOIN "
                  "orders o ON o.user_id = u.id JOIN order_items i ON "
                  "i.order_id = o.id GROUP BY u.name"]):
        for fmt in ([], ["--json"], ["--json", "--rows"]):
            code, out, err = run_cli(["verify", *argv, *fmt], monkeypatch, shop)
            outputs += [out, err]
    outputs.append((shop / ".truequery" / "session.json").read_text())
    outputs.append((shop / ".truequery" / "evidence.jsonl").read_text())
    blob = "\n".join(outputs)
    for value in PII_VALUES:
        assert value not in blob, value
    assert "result/join-fanout" in blob  # the checks did run


def test_text_output_shape(monkeypatch, shop):
    code, out, _ = run_cli(["verify", "--sql", FANOUT_SQL, "--target", "shape"],
                           monkeypatch, shop)
    assert code == 1
    assert "TrueQuery receipt" in out and "\nFound        1 warning (result/join-fanout" in out
    assert "\nNot checked  result/duplicate-output-grain on shape:" in out
    assert "clean" not in out and "verified" not in out.lower()
    json.dumps(out)


# -- fix round 2: the result table (stdout only) ---------------------------------
USERS_CONTRACT = (
    "version: 2\ndataset: users\ntable: users\nkeys: [id]\ngrain: one row per user\n"
    "columns:\n  id: {type: integer}\n  name: {type: string, pii: true}\n"
    "  country: {type: string}\n  signup_local: {type: string, pii: true}\n"
    "  active: {type: integer}\n")


def _pii_shop(tmp_path, extra=""):
    shop = make_shop(tmp_path, extra=extra)
    (shop / "contracts").mkdir()
    (shop / "contracts" / "users.yaml").write_text(USERS_CONTRACT, encoding="utf-8")
    return shop


def test_result_table_shows_values_on_stdout_only(tmp_path, monkeypatch):
    shop = make_shop(tmp_path)
    sql = ("SELECT SUM(amount) AS revenue_marker FROM orders "
           "WHERE status = 'paid'")
    code, out, err = run_cli(["verify", "--sql", sql], monkeypatch, shop)
    total = str(sum(o[2] for o in S.ORDERS if o[3] == "paid"))
    table = out.split("TrueQuery receipt")[0]
    assert "Result: 1 row\nrevenue_marker\n" in table and total in table
    receipt = out.split("TrueQuery receipt")[1]
    assert total not in receipt and total not in err
    code, jout, jerr = run_cli(["verify", "--sql", sql, "--json"], monkeypatch, shop)
    assert total not in jout and total not in jerr and "rows" not in json.loads(jout)
    for name in ("session.json", "evidence.jsonl"):
        assert total not in (shop / ".truequery" / name).read_text()


def test_json_rows_masked_and_capped(tmp_path, monkeypatch):
    shop = _pii_shop(tmp_path)
    code, doc, _ = verify_json(
        ["--sql", "SELECT UPPER(u.name) AS shout, u.country, a.sku FROM users u "
         "CROSS JOIN order_items a", "--rows"], monkeypatch, shop)
    assert doc["columns"] == ["shout", "country", "sku"]
    assert len(doc["rows"]) == 20 and doc["row_count"] == 54
    assert all(r[0] == "<pii>" and r[1] in {"DE", "FR", "US"} for r in doc["rows"])
    # evidence never takes the rows, even with --rows
    assert "DE" not in (shop / ".truequery" / "evidence.jsonl").read_text()


def test_rows_needs_json(monkeypatch, shop):
    code, _, err = run_cli(["verify", "--sql", "SELECT 1", "--rows"],
                           monkeypatch, shop)
    assert code == 2 and "--rows goes with --json" in err


@pytest.mark.parametrize("sql", [
    "SELECT name FROM users",
    "SELECT u.name AS who FROM users u",
    "SELECT * FROM users",
    "SELECT signup_local || '' AS x FROM users",
    "WITH t AS (SELECT name AS n2 FROM users) SELECT n2 AS name FROM t",
    "WITH t AS (SELECT name AS n2 FROM users) SELECT n2 FROM t",
    "SELECT y FROM (SELECT x AS y FROM (SELECT lower(name) AS x FROM users) a) b",
    "SELECT * FROM (SELECT name AS n3, country FROM users) s",
])
def test_pii_masked_in_table(tmp_path, monkeypatch, sql):
    shop = _pii_shop(tmp_path)
    code, out, err = run_cli(["verify", "--sql", sql], monkeypatch, shop)
    for value in PII_VALUES:
        assert value not in out + err, (sql, value)
    assert "<pii>" in out


def test_first_20_and_truncated(tmp_path, monkeypatch):
    shop = make_shop(tmp_path, extra="verify_query: {max_rows: 30}\n")
    sql = "SELECT a.sku, b.sku AS s2 FROM order_items a CROSS JOIN order_items b"
    _, out, _ = run_cli(["verify", "--sql", sql], monkeypatch, shop)
    assert "Result: first 20 of 30 rows (truncated at max_rows)" in out
    table = out.split("\n\nTrueQuery receipt")[0].split("Result: ")[1]
    assert len(table.splitlines()) == 1 + 2 + 20
    shop2 = make_shop(tmp_path / "b")
    _, out, _ = run_cli(["verify", "--sql", sql], monkeypatch, shop2)
    assert "Result: first 20 of 81 rows\n" in out


def test_cells_null_and_long_text():
    from truequery import resultcheck as RC
    from truequery.adapters.base import QueryResult
    res = QueryResult(columns=("a", "b"), rows=(("x" * 100, None), ("l1\nl2", 3)),
                      row_count=2, truncated=False, bytes_scanned=None,
                      duration_ms=1, query_sha256="x")
    text = RC.render_result_table(res, set())
    lines = text.splitlines()
    assert lines[0] == "Result: 2 rows"
    assert lines[3] == "x" * 79 + "… | NULL"
    assert lines[4].startswith("l1\\nl2 ")
    empty = QueryResult(columns=("a",), rows=(), row_count=0, truncated=False,
                        bytes_scanned=None, duration_ms=1, query_sha256="x")
    assert RC.render_result_table(empty, set()).splitlines()[0] == "Result: 0 rows"


# -- COUNT of a repeated table's key that means "count the joined rows" ----------
# In the shop: Ann (DE) has orders 101 and 102; Di (US) has 105 and 106; Ed
# (US) and Fay (FR) have none; order 101 has three items, 103 has two.
USERS_ORDERS = "FROM users u JOIN orders o ON o.user_id = u.id"
PERCENT_PAID = ("100.0 * SUM(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END) "
                "/ COUNT(u.id)")


def fanout(sql, monkeypatch, shop, conn):
    code, doc, _ = q(sql, monkeypatch, shop, conn)
    found = by_rule(doc, "result/join-fanout")
    if len(found) > 1:   # SUM(o.amount) / COUNT(u.id): the repeated table's
        found = [f for f in found if f["metrics"]["table"] == "users"]
    (f,) = found
    return code, f


@pytest.mark.parametrize("sql,meant", [
    # One entity picked by the WHERE: "how many orders does Ann have?"
    (f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name = 'Ann'", "one row picked"),
    (f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.id = 1", "one row picked"),
    (f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE ('Ann') = u.name "
     "AND o.amount > 0", "one row picked"),
    (f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE (u.name IN ('Ann'))",
     "one row picked"),
    (f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE name = 'Ann'", "one row picked"),
    (f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.country = 'DE' "
     "AND u.active = 1", "one row picked"),
    ('SELECT COUNT("U"."id") AS n FROM "users" AS "U" JOIN orders o '
     'ON o.user_id = "U"."id" WHERE "U"."name" = \'Ann\'', "one row picked"),
    (f"SELECT o.status, COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name = 'Ann' "
     "GROUP BY o.status", "one row picked"),
    (f"SELECT COUNT(CASE WHEN o.amount > 100 THEN u.id END) AS n {USERS_ORDERS} "
     "WHERE u.name = 'Ann'", "one row picked"),
    ("SELECT COUNT(u.id) AS n FROM orders o LEFT JOIN users u "
     "ON o.user_id = u.id WHERE u.name = 'Ann'", "one row picked"),
    # One entity per group.
    (f"SELECT u.id, COUNT(u.id) AS n {USERS_ORDERS} GROUP BY u.id",
     "grouped by its key"),
    (f"SELECT u.id AS who, COUNT(u.id) AS n {USERS_ORDERS} GROUP BY 1",
     "grouped by its key"),
    (f"SELECT u.name, COUNT(u.id) AS n {USERS_ORDERS} GROUP BY u.id, u.name "
     "HAVING COUNT(u.id) > 1", "grouped by its key"),
])
def test_count_of_the_joined_rows_is_not_a_finding(monkeypatch, shop, conn, sql,
                                                   meant):
    _, f = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "pass", f
    # not a bare pass: the rows repeat, and the COUNT counts joined rows
    assert "users rows repeat after the join" in f["why"]
    some = "some of the joined rows" if "CASE" in sql else "joined rows"
    assert f" counts {some}, one per " in f["why"]
    assert f["fix"] == ""
    m = f["metrics"]
    assert m["joined_rows"] > m["distinct_keys"] and m["rows_per_key"] > 1
    assert m["counts_joined_rows"] == meant


@pytest.mark.parametrize("sql", [
    # No pin.
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS}",
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE o.status = 'paid'",
    # Not one literal, not a top-level AND, or not one row of users.
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name IN ('Ann', 'Di')",
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name = 'Ann' OR o.amount > 0",
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE NOT (u.name = 'Bob')",
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name LIKE 'Ann'",
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name <= 'Ann'",
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.active = 1",
    # Two US users, and only one has orders: one is left by the join.
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.country = 'US'",
    # One user left by a filter on orders.
    f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE o.amount < 5000 AND o.amount > 2000 "
    "AND o.status = 'paid' OR o.id = 106",
    # SUM and AVG of the repeated table's column, and COUNT beside them.
    "SELECT SUM(o.amount) AS s FROM orders o JOIN order_items i "
    "ON i.order_id = o.id WHERE o.id = 101",
    "SELECT AVG(o.amount) AS s FROM orders o JOIN order_items i "
    "ON i.order_id = o.id",
    "SELECT COUNT(o.id) AS n, SUM(o.amount) AS s FROM orders o "
    "JOIN order_items i ON i.order_id = o.id WHERE o.id = 101",
    "SELECT o.id, COUNT(o.id) AS n, AVG(o.amount) AS s FROM orders o "
    "JOIN order_items i ON i.order_id = o.id GROUP BY o.id",
    f"SELECT {PERCENT_PAID} AS pct, SUM(u.active) AS a {USERS_ORDERS}",
    # A column that isn't the key.
    f"SELECT COUNT(u.country) AS n {USERS_ORDERS} WHERE u.name = 'Ann'",
    # Grouped by something else.
    f"SELECT u.country, COUNT(u.id) AS n {USERS_ORDERS} GROUP BY u.country",
    # A LEFT JOIN counts 1 for a user with no orders.
    "SELECT u.id, COUNT(u.id) AS n FROM users u LEFT JOIN orders o "
    "ON o.user_id = u.id GROUP BY u.id",
    "SELECT COUNT(u.id) AS n FROM users u LEFT JOIN orders o "
    "ON o.user_id = u.id WHERE u.name = 'Ann'",
    "SELECT " + PERCENT_PAID + " AS pct FROM users u LEFT JOIN orders o "
    "ON o.user_id = u.id",
    # Orders per user, not a percentage.
    f"SELECT COUNT(*) * 1.0 / COUNT(u.id) AS per_user {USERS_ORDERS}",
    f"SELECT 100.0 * COUNT(*) / COUNT(u.id) AS per_user {USERS_ORDERS}",
    f"SELECT SUM(o.amount) / COUNT(u.id) AS per_user {USERS_ORDERS}",
    f"SELECT SUM(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END) * 1.0 "
    f"/ COUNT(u.id) AS paid_per_user {USERS_ORDERS}",
    # The condition is about the user: a percentage of users, weighted by orders.
    f"SELECT 100.0 * SUM(CASE WHEN u.country = 'DE' THEN 1 ELSE 0 END) "
    f"/ COUNT(u.id) AS pct {USERS_ORDERS}",
    # COUNT(CASE … ELSE 0 END) counts every row.
    f"SELECT 100.0 * COUNT(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END) "
    f"/ COUNT(u.id) AS pct {USERS_ORDERS}",
    # A ratio stays a finding: of the joined rows, or of users? The SQL is
    # the same. So does one per user, or for one user.
    f"SELECT {PERCENT_PAID} AS pct {USERS_ORDERS}",
    f"SELECT {PERCENT_PAID} AS pct {USERS_ORDERS} WHERE u.name = 'Ann'",
    f"SELECT u.id, COUNT(*) * 1.0 / COUNT(u.id) AS per_user {USERS_ORDERS} "
    "GROUP BY u.id",
    f"SELECT 100.0 * COUNT(u.id) / COUNT(*) AS pct {USERS_ORDERS}",
    # A percentage, beside a plain COUNT of users.
    f"SELECT COUNT(u.id) AS users, {PERCENT_PAID} AS pct {USERS_ORDERS}",
])
def test_count_over_repeated_rows_still_fires(monkeypatch, shop, conn, sql):
    code, f = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail" and code == 1, f
    assert "counts_joined_rows" not in f["metrics"]


def lite_shop(tmp_path, *statements):
    """The fixture shop's SQLite copy, with more tables or rows."""
    import sqlite3
    root = make_shop(tmp_path, default="lite", duck=False)
    con = sqlite3.connect(root / "data" / "shop.sqlite")
    for statement in statements:
        con.execute(statement)
    con.commit()
    con.close()
    return root


@pytest.mark.parametrize("end", [
    "WHERE u.name = 'Ann'", "WHERE u.name = 'Ann' AND {other} > 0",
    "GROUP BY u.id"])
@pytest.mark.parametrize("other,join", [
    # Ann's orders times Ann's logins: the joined rows are no table's rows.
    ("l.id", "JOIN logins l ON l.user_id = u.id"),
    # The items of Ann's orders: not her orders, whatever the column says.
    ("i.order_id", "JOIN order_items i ON i.order_id = o.id"),
])
def test_count_with_a_second_one_to_many_join_still_fires(
        tmp_path, monkeypatch, other, join, end):
    root = lite_shop(
        tmp_path, "CREATE TABLE logins (id INTEGER PRIMARY KEY, user_id INTEGER)",
        "INSERT INTO logins VALUES (1, 1), (2, 1), (3, 4)")
    sql = f"SELECT COUNT(u.id) AS n_orders {USERS_ORDERS} {join} {end}"
    _, f = fanout(sql.format(other=other), monkeypatch, root, "lite")
    assert f["status"] == "fail", f
    # COUNT(*) would count the same items, so the ratio's fix doesn't offer it
    ratio = f"SELECT {PERCENT_PAID} AS pct {USERS_ORDERS} {join}"
    _, f = fanout(ratio, monkeypatch, root, "lite")
    assert f["status"] == "fail" and "COUNT(*)" not in f["fix"]


@pytest.mark.parametrize("end", ["WHERE u.name = 'Ann'", "GROUP BY u.id"])
@pytest.mark.parametrize("inner", [
    # The items of Ann's orders again, with the second join out of sight.
    "SELECT o.user_id FROM orders o JOIN order_items i ON i.order_id = o.id",
    "SELECT user_id FROM orders UNION ALL SELECT user_id FROM orders",
    # Fine in fact, but nothing checks what a CTE's rows are.
    "SELECT user_id FROM orders WHERE amount > 1",
])
def test_count_over_a_cte_or_subquery_keeps_the_finding(
        monkeypatch, shop, conn, inner, end):
    for sql in (
            f"WITH x AS ({inner}) SELECT COUNT(u.id) AS n_orders "
            f"FROM users u JOIN x ON x.user_id = u.id {end}",
            "SELECT COUNT(u.id) AS n_orders FROM users u "
            f"JOIN ({inner}) x ON x.user_id = u.id {end}"):
        code, f = fanout(sql, monkeypatch, shop, conn)
        assert f["status"] == "fail" and code == 1, f


@pytest.mark.parametrize("end", ["WHERE u.name = 'Ann'", "GROUP BY u.id"])
def test_count_with_a_lookup_join_is_not_a_finding(tmp_path, monkeypatch, end):
    root = lite_shop(tmp_path, "CREATE TABLE states (code TEXT PRIMARY KEY)",
                     "INSERT INTO states SELECT DISTINCT status FROM orders")
    sql = (f"SELECT COUNT(u.id) AS n {USERS_ORDERS} "
           f"JOIN states s ON s.code = o.status {end}")
    _, f = fanout(sql, monkeypatch, root, "lite")
    assert f["status"] == "pass" and "one per orders row" in f["why"], f


@pytest.mark.parametrize("end", [
    "WHERE a.account_id = 1", "GROUP BY a.account_id"])
def test_declared_key_that_repeats_keeps_the_finding(tmp_path, monkeypatch, end):
    """The contract says one row per account, the table holds history."""
    root = lite_shop(
        tmp_path, "CREATE TABLE accounts (account_id INTEGER, plan TEXT)",
        "INSERT INTO accounts VALUES (1, 'old'), (1, 'new'), (2, 'new')",
        "CREATE TABLE logins (id INTEGER PRIMARY KEY, account_id INTEGER)",
        "INSERT INTO logins VALUES (1, 1), (2, 1), (3, 2)")
    (root / "contracts").mkdir()
    (root / "contracts" / "accounts.yaml").write_text(
        "version: 2\ndataset: accounts\ntable: accounts\n"
        "grain: one row per account\nkeys: [account_id]\n", encoding="utf-8")
    sql = ("SELECT COUNT(a.account_id) AS logins FROM accounts a "
           f"JOIN logins l ON l.account_id = a.account_id {end}")
    _, doc, _ = q(sql, monkeypatch, root, "lite")
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail", f


def test_category_that_holds_one_row_keeps_the_finding(tmp_path, monkeypatch):
    """One user in France today: a country, not one picked user."""
    root = lite_shop(
        tmp_path, "INSERT INTO users SELECT 100 + value, 'user ' || value, "
        "CASE WHEN value = 1 THEN 'FR' ELSE 'US' END, '2024-01-01', 1 "
        "FROM json_each('[1,2,3,4,5,6,7,8]')",
        "INSERT INTO orders SELECT 900 + value, 101, 10, 'paid', 'x', NULL "
        "FROM json_each('[1,2]')")
    count = f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE "
    _, f = fanout(count + "u.country = 'FR'", monkeypatch, root, "lite")
    assert f["status"] == "fail", f
    _, f = fanout(count + "u.name = 'user 1'", monkeypatch, root, "lite")
    assert f["status"] == "pass", f


def test_ratio_fix_names_both_readings(monkeypatch, shop, conn):
    for hundred in ("", "100.0 * "):
        sql = (f"SELECT {hundred}SUM(CASE WHEN o.status = 'paid' THEN 1 ELSE 0 "
               f"END) * 1.0 / COUNT(u.id) AS r {USERS_ORDERS}")
        _, f = fanout(sql, monkeypatch, shop, conn)
        assert f["status"] == "fail"
        assert "COUNT(DISTINCT u.id)" in f["fix"] and "COUNT(*)" in f["fix"]
        # no second reading over a LEFT JOIN: COUNT(*) counts unmatched users
        left = sql.replace("JOIN orders", "LEFT JOIN orders")
        _, f = fanout(left, monkeypatch, shop, conn)
        assert f["status"] == "fail" and "COUNT(*)" not in f["fix"]


def test_ratio_fix_over_distinct_users_has_one_reading(monkeypatch, shop, conn):
    """Distinct users on top: dividing by COUNT(*) would be wrong."""
    sql = ("SELECT 100.0 * COUNT(DISTINCT CASE WHEN o.status = 'paid' "
           f"THEN u.id END) / COUNT(u.id) AS pct {USERS_ORDERS}")
    _, f = fanout(sql, monkeypatch, shop, conn)
    assert f["status"] == "fail"
    assert "COUNT(DISTINCT u.id)" in f["fix"] and "COUNT(*)" not in f["fix"]


def test_pass_line_names_the_aggregate_as_written(tmp_path, monkeypatch):
    root = lite_shop(
        tmp_path, "CREATE TABLE seats (hall INTEGER, seat INTEGER, kind TEXT, "
        "PRIMARY KEY (hall, seat))",
        "INSERT INTO seats VALUES (1, 1, 'a'), (1, 2, 'b'), (2, 1, 'c')",
        "CREATE TABLE visits (id INTEGER PRIMARY KEY, hall INTEGER, seat INTEGER)",
        "INSERT INTO visits VALUES (1, 1, 1), (2, 1, 1), (3, 1, 2)")
    sql = ("SELECT COUNT(CASE WHEN v.id > 1 THEN St.seat END) AS n FROM seats St "
           "JOIN visits v ON v.hall = St.hall AND v.seat = St.seat "
           "WHERE St.kind = 'a'")
    _, doc, _ = q(sql, monkeypatch, root, "lite")
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "pass"
    assert ("seats rows repeat after the join (2 joined rows for 1 distinct seats "
            "(hall, seat)) and COUNT(CASE WHEN … THEN St.seat END) counts some of "
            "the joined rows, one per visits row (the WHERE picks one seats row)"
            ) in f["why"]
    # Tied on half of the key, the joined rows aren't one per visit.
    _, doc, _ = q(sql.replace(" AND v.seat = St.seat", ""), monkeypatch, root,
                  "lite")
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail"


def test_at_most_three_extra_queries_and_they_run_last(tmp_path, monkeypatch):
    """Four tables picked by a literal: the fourth keeps its finding, and the
    checks after join-fanout have already run."""
    names = ["a", "b", "c", "d"]
    root = lite_shop(tmp_path, *(s for n in names for s in (
        f"CREATE TABLE {n} (id INTEGER PRIMARY KEY, label TEXT)",
        f"INSERT INTO {n} VALUES (1, '{n}1'), (2, '{n}2')")),
        "CREATE TABLE facts (id INTEGER PRIMARY KEY, "
        + ", ".join(f"{n}_id INTEGER" for n in names) + ")",
        "INSERT INTO facts VALUES (1,1,1,1,1), (2,1,1,1,1), (3,2,2,2,2)")
    sql = ("SELECT " + ", ".join(f"COUNT({n}.id) AS n{n}" for n in names)
           + " FROM facts f " + " ".join(
               f"JOIN {n} ON {n}.id = f.{n}_id" for n in names)
           + " WHERE " + " AND ".join(f"{n}.label = '{n}1'" for n in names))
    code, doc, _ = q(sql, monkeypatch, root, "lite")
    found = by_rule(doc, "result/join-fanout")
    assert [f["status"] for f in found] == ["pass", "fail", "fail", "fail"], found
    asked = [x["purpose"] for x in doc["evidence_record"]["queries"]]
    settled = [i for i, p in enumerate(asked) if "what COUNT counts" in p]
    assert len(settled) == 3 and settled == list(range(len(asked)))[-3:], asked


def test_count_of_joined_rows_receipt_and_exit(monkeypatch, shop, conn):
    sql = f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name = 'Ann'"
    code, out, _ = run_cli(["verify", "--sql", sql, "--connection", conn],
                           monkeypatch, shop)
    assert code == 0, out
    (line,) = [ln for ln in out.splitlines() if ln.startswith("Result ")]
    assert "users rows repeat after the join" in line
    assert "counts joined rows" in line
    assert "no fan-out on" not in out and "no result findings" in out
    # what the WHERE compares with never reaches the message
    assert "Ann" not in line.partition("):")[2]


def test_pin_query_that_cannot_run_keeps_the_finding(monkeypatch, shop):
    from truequery import resultcheck as RC
    monkeypatch.setattr(RC, "MAX_PROBES", 1)
    monkeypatch.setattr(RC.Runner.__init__, "__defaults__", (1,))
    sql = f"SELECT COUNT(u.id) AS n {USERS_ORDERS} WHERE u.name = 'Ann'"
    _, f = fanout(sql, monkeypatch, shop, "lite")
    assert f["status"] == "fail", f


@pytest.mark.parametrize("dialect,sql,ran", [
    ("mysql", "SELECT COUNT(u.id) FROM `users` u JOIN posts p ON p.owner = u.id "
     'WHERE `u`.`name` = "Ann"', "(SELECT COUNT(*) FROM `users` AS u WHERE"),
    ("postgres", "SELECT COUNT(u.id) FROM shop.users u JOIN shop.posts p "
     "ON p.owner = u.id WHERE u.joined = DATE '2024-01-01'", "FROM shop.users AS u"),
    ("duckdb", "SELECT u.id, COUNT(u.id) FROM users u JOIN posts p "
     "ON p.owner = u.id GROUP BY u.id",
     "SELECT DISTINCT id AS _tq_c0 FROM users AS u"),
    # Nothing to look up: a parameter, WITH ROLLUP's total row, GROUP BY ALL.
    ("postgres", "SELECT COUNT(u.id) FROM users u JOIN posts p ON p.owner = u.id "
     "WHERE u.name = $1", None),
    ("mysql", "SELECT u.id, COUNT(u.id) FROM users u JOIN posts p "
     "ON p.owner = u.id GROUP BY u.id WITH ROLLUP", None),
    ("duckdb", "SELECT u.id, COUNT(u.id) FROM users u JOIN posts p "
     "ON p.owner = u.id GROUP BY ALL", None),
])
def test_joined_rows_queries_per_dialect(dialect, sql, ran):
    """The extra query is valid, read-only SQL in the query's own dialect,
    and no answer from it leaves the finding as it was."""
    from truequery import joinedrows as JR
    from truequery import resultcheck as RC
    from truequery.adapters import sql_gate
    sent = []

    class Runner:
        adapter, attempts, max_probes = None, 0, 40

        def left_ms(self):
            return 1000

        def run(self, text, purpose):
            sent.append(text)
            return None, "not run"
    runner = Runner()
    runner.dialect = dialect
    shape = RC.parse_shape(sql, dialect)
    measures, _ = RC._measures(shape)
    name, node = shape.sources["u"]
    findings = ["the finding"]
    JR.settle(findings, [JR.Case(0, shape, "u", name, node, ("id",),
                                 [a for _, a in measures], 9, 1)],
              runner, {}, {})
    assert findings == ["the finding"]
    if ran is None:
        assert sent == []
        return
    (text,) = sent
    assert ran in text
    assert sql_gate.check_readonly(text, dialect).ok, text
