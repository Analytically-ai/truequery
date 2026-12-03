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
    ("SELECT o.id, SUM(o.amount) OVER (PARTITION BY o.user_id) AS s FROM orders o "
     "JOIN order_items i ON i.order_id = o.id", "window functions"),
    ("SELECT COUNT(DISTINCT o.id) AS n FROM orders o JOIN order_items i "
     "ON i.order_id = o.id",
     "its only aggregates are DISTINCT ones, which repeated rows don't change"),
    ("SELECT o.id FROM orders o JOIN order_items i ON i.order_id = o.id UNION "
     "SELECT id FROM users", "set operations"),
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
