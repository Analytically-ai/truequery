"""MySQL through the CLI and MCP on a real MySQL (TRUEQUERY_TEST_MYSQL_DSN):
`init --from-db`, `verify` (contracts on MySQL tables), `verify --schema`,
`verify --query` with every result check, `--reconcile`, `--metric`,
declared `reconciles_with`, `context`, and the MCP database tools. The
user check, caps, pii masking and scrubbed errors apply everywhere."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

import mysql_shop
import userconfig
from resultcheck_shop import S, by_rule, make_shop, run_cli
from truequery import cli, settings

ENV = "TQ_SHOP_MYSQL_DSN"
FANOUT_SQL = ("SELECT SUM(o.amount) AS revenue FROM orders o "
              "JOIN order_items i ON i.order_id = o.id WHERE o.status = 'paid'")
PII_VALUES = [u[1] for u in S.USERS] + [u[3] for u in S.USERS] + [
    "ann@example.com", "bob@example.com"]
USERS_CONTRACT = (
    "version: 2\ndataset: users\ntable: users\nkeys: [id]\ngrain: one row per user\n"
    "columns:\n  id: {type: integer}\n  name: {type: string, pii: true}\n"
    "  country: {type: string}\n  signup_local: {type: string, pii: true}\n"
    "  active: {type: integer}\n")
RAW_CLICKS = """version: 2
dataset: raw_clicks
kind: table
location: {{connection: shop_my, relation: {db}.raw_clicks}}
grain: one row per click
keys: [[user_id, page, ts]]
columns:
  user_id: {{type: integer}}
  page: {{type: string}}
  ts: {{type: string}}
"""


@pytest.fixture(scope="module")
def shop():
    s = mysql_shop.Shop()
    yield s
    s.drop()


def tq(capsys, root: Path, *argv: str):
    old = os.getcwd()
    os.chdir(root)
    try:
        code = cli.main(list(argv))
    finally:
        os.chdir(old)
    out = capsys.readouterr()
    return code, out.out, out.err


def project(tmp_path, monkeypatch, shop, who="ro", extra="", conn_extra="",
            name="proj"):
    monkeypatch.setenv(ENV, shop.dsn(who))
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        f"  shop_my: {{kind: mysql, dsn_env: {ENV}{conn_extra}}}\n"
        f"default_connection: shop_my\n{extra}```\n", encoding="utf-8")
    return root


def q(root, monkeypatch, sql, *extra):
    code, out, err = run_cli(["verify", "--sql", sql, *extra, "--json"],
                             monkeypatch, root)
    return code, (json.loads(out) if out.strip() else None), err


# -- init --from-db, verify, verify --schema ------------------------------------

def test_init_from_db_on_the_shop(capsys, tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    code, out, err = tq(capsys, root, "init", "--from-db", "shop_my",
                        "--schema", shop.db)
    assert code == 0, err
    for name in ("customers", "orders", "order_items", "users", "raw_clicks"):
        assert f"wrote contracts/{name}.yaml (draft)" in out
    assert "no table was scanned" in out
    text = (root / "contracts" / "customers.yaml").read_text()
    doc = yaml.safe_load(text)
    assert doc["location"] == {"connection": "shop_my",
                               "relation": f"{shop.db}.customers"}
    assert doc["keys"] == ["id", "email"] and doc["kind"] == "table"
    assert doc["columns"]["signed_up"]["time_zone"] == "UTC"
    assert doc["columns"]["last_seen"]["time_zone"] == "naive"
    assert doc["columns"]["credit"]["type"] == "number"
    assert "pii: true" in text
    assert "customers.last_seen: the column is datetime (no zone)" in out
    assert "customers.email: looks like personal data" in out
    assert yaml.safe_load((root / "contracts" / "order_items.yaml").read_text())[
        "keys"] == [["order_id", "sku"]]
    code, out, err = tq(capsys, root, "contract", "validate")
    assert code == 0, out + err
    # Never overwrites.
    code, out, _ = tq(capsys, root, "init", "--from-db", "shop_my")
    assert code == 0 and "0 draft contracts written" in out


def test_verify_passes_then_fails_on_a_duplicate_key(capsys, tmp_path,
                                                     monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    tq(capsys, root, "init", "--from-db", "shop_my", "--tables",
       "orders,users,customers")
    code, out, err = tq(capsys, root, "verify")
    assert code in (0, 3), out + err
    assert "Verified" in out and f"connection shop_my, table {shop.db}.orders" in out
    assert "Found" not in out
    # TIMESTAMP is UTC in MySQL: the contract's UTC passes on its type.
    assert "MySQL column 'signed_up'" not in out or "Found" not in out
    (root / "contracts" / "raw_clicks.yaml").write_text(RAW_CLICKS.format(db=shop.db))
    code, out, err = tq(capsys, root, "verify", "raw_clicks")
    assert code == 1, out + err
    assert "Found" in out and "raw_clicks" in out
    ev = (root / ".truequery" / "evidence.jsonl").read_text()
    assert '"status": "failed"' in ev


def test_verify_schema_added_dropped_retyped(capsys, tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    tq(capsys, root, "init", "--from-db", "shop_my", "--tables", "customers")
    code, out, _ = tq(capsys, root, "verify", "--schema")
    assert code == 0 and "Matches" in out
    t = f"{shop.db}.customers"
    shop.run_admin([f"ALTER TABLE {t} ADD COLUMN note TEXT",
                    f"ALTER TABLE {t} DROP COLUMN credit",
                    f"ALTER TABLE {t} MODIFY signed_up VARCHAR(40) NOT NULL",
                    f"ALTER TABLE {t} DROP INDEX email"])
    try:
        code, out, _ = tq(capsys, root, "verify", "--schema",
                          "--connection", "shop_my")
        assert code == 1
        assert "column note is in the table but not in the contract" in out
        assert "column credit is in the contract but not in the table" in out
        assert ("column signed_up: the contract says timestamp, the table has "
                "varchar(40)") in out
        assert ("key (email) is declared in the contract, but the database "
                "doesn't enforce it") in out
        code, out, _ = tq(capsys, root, "verify", "--schema", "--json")
        doc = json.loads(out)
        assert doc["exit_code"] == 1 and len(doc["tables"][0]["differences"]) == 4
    finally:
        shop.run_admin([f"ALTER TABLE {t} DROP COLUMN note",
                        f"ALTER TABLE {t} ADD COLUMN credit DECIMAL(10,2)",
                        f"ALTER TABLE {t} MODIFY signed_up TIMESTAMP NOT NULL",
                        f"ALTER TABLE {t} ADD UNIQUE KEY email (email)"])


@pytest.mark.parametrize("who", ["super", "defrole", "file", "temp"])
def test_cli_refuses_a_write_user_exit_2(capsys, tmp_path, monkeypatch, shop, who):
    root = project(tmp_path, monkeypatch, shop, who=who)
    (root / "contracts").mkdir()
    (root / "contracts" / "raw_clicks.yaml").write_text(RAW_CLICKS.format(db=shop.db))
    for argv in (["init", "--from-db", "shop_my"], ["verify", "--schema"],
                 ["verify"], ["verify", "--sql", "SELECT 1 AS x"],
                 ["verify", "--reconcile", "orders", "orders"]):
        code, out, err = tq(capsys, root, *argv)
        assert code == 2, (argv, out, err)
        assert "the user can do more than read its data, so TrueQuery won't use it" in err, argv
        assert "GRANT SELECT, SHOW VIEW ON" in err
        assert settings.write_role_snippet(str(root), "shop_my") in err
        assert "config.yaml), not DATA.md" in err


def test_allow_write_role_warns_in_every_run(capsys, tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop, who="defrole")
    userconfig.allow_write_role_for(root, "shop_my")
    note = "connected as a role that can write; reads only, in a read-only transaction"
    code, out, err = tq(capsys, root, "init", "--from-db", "shop_my",
                        "--tables", "orders")
    assert code == 0 and note in out and note in err
    for argv in (["verify"], ["verify", "--schema"], ["verify", "--json"]):
        code, out, err = tq(capsys, root, *argv)
        assert note in out, argv
    code, out, err = tq(capsys, root, "verify", "--sql",
                        "SELECT COUNT(*) AS n FROM orders")
    assert code == 0, err
    assert "\nWarning      connection shop_my uses a role that can write" in out


# -- verify --query and the result checks ---------------------------------------

def test_fanout_fires_outer_join_quiet_and_the_fix(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    code, doc, _ = q(root, monkeypatch, FANOUT_SQL)
    assert code == 1 and doc["dialect"] == "mysql"
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail"
    assert f["metrics"]["joined_rows"] == 7 and f["metrics"]["distinct_keys"] == 4
    assert f["metrics"]["key"] == ["id"]
    purposes = [x["purpose"] for x in doc["evidence_record"]["queries"]]
    assert purposes[:2] == ["query", "result/join-fanout on orders"]
    outer = ("SELECT u.id, COUNT(o.id) AS orders FROM users u LEFT JOIN orders o "
             "ON o.user_id = u.id GROUP BY u.id")
    code, doc, _ = q(root, monkeypatch, outer, "--grain", "id")
    assert code == 0
    assert by_rule(doc, "result/join-fanout")[0]["status"] == "pass"
    fixed = ("SELECT SUM(o.amount) AS revenue FROM orders o WHERE o.status = 'paid' "
             "AND EXISTS (SELECT 1 FROM order_items i WHERE i.order_id = o.id)")
    code, out, _ = run_cli(["verify", "--sql", fixed], monkeypatch, root)
    assert code == 0 and "23800" in out


def test_backticks_and_database_qualified_names(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    sql = (f"SELECT SUM(`o`.`amount`) AS `revenue` FROM `{shop.db}`.`orders` `o` "
           f"JOIN {shop.db}.order_items i ON i.order_id = o.id "
           "WHERE o.status = 'paid' -- revenue\n;")
    code, doc, _ = q(root, monkeypatch, sql)
    (f,) = by_rule(doc, "result/join-fanout")
    assert code == 1 and f["status"] == "fail"
    assert f["metrics"]["table"] == f"{shop.db}.orders"
    assert f["metrics"]["key"] == ["id"]


def test_grain_empty_all_null_value_and_null_input(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    code, doc, _ = q(root, monkeypatch, "SELECT user_id, amount FROM orders",
                     "--grain", "user_id")
    (g,) = by_rule(doc, "result/duplicate-output-grain")
    assert code == 1 and g["status"] == "fail" and g["metrics"]["duplicate_tuples"] == 2
    code, doc, _ = q(root, monkeypatch,
                     "SELECT status, COUNT(*) AS n FROM orders "
                     "WHERE status = 'refunded' GROUP BY status")
    (e,) = by_rule(doc, "result/empty-result")
    assert code == 1 and e["status"] == "fail"
    assert e["metrics"]["tables_with_rows"] == ["orders"]
    code, doc, _ = q(root, monkeypatch, "SELECT id, discount_code FROM orders")
    (n,) = by_rule(doc, "result/all-null-column")
    assert code == 1 and n["metrics"]["columns"] == ["discount_code"]
    code, doc, err = q(root, monkeypatch,
                       "SELECT SUM(amount) AS total FROM orders WHERE status = 'Paid!'")
    assert code == 1, err
    (v,) = by_rule(doc, "result/value-not-in-column")
    assert v["status"] == "fail"


def test_timeout_and_row_cap(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop,
                   extra="verify_query: {timeout_ms: 300, max_rows: 2}\n")
    code, _, err = run_cli(["verify", "--sql", mysql_shop.SLOW_SQL], monkeypatch, root)
    assert code == 3 and "300 ms" in err
    _, doc, _ = q(root, monkeypatch, "SELECT user_id, discount_code FROM orders",
                  "--grain", "user_id")
    assert doc["row_count"] == 2 and doc["evidence_record"]["truncated"] is True


def test_gate_refusal_on_the_cli(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    for sql, words in (("SELECT 1 /*! , SLEEP(5) */", "executable comment"),
                       ("SELECT * FROM orders INTO OUTFILE '/tmp/tq_x'", "INTO"),
                       ("SELECT SLEEP(5)", "sleep")):
        code, out, err = run_cli(["verify", "--sql", sql], monkeypatch, root)
        assert code == 2 and "not run" in err and words in err, (sql, err)


def test_pii_masked_and_errors_scrubbed(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    (root / "contracts").mkdir()
    (root / "contracts" / "users.yaml").write_text(USERS_CONTRACT, encoding="utf-8")
    code, out, err = run_cli(["verify", "--sql", "SELECT u.name AS who, country "
                              "FROM users u"], monkeypatch, root)
    assert code == 0 and "<pii>" in out and "DE" in out
    blob = out + err
    # MySQL prints the query near a syntax error: the literal goes. The
    # read-only check parses ILIKE, so the query reaches the server.
    code, out, err = run_cli(["verify", "--sql", "SELECT name FROM users WHERE "
                              "name = 'Ann' AND email ILIKE 'ann@example.com'"],
                             monkeypatch, root)
    assert code == 3 and "the query couldn't run" in err, err
    blob += out + err
    code, out, err = run_cli(["verify", "--sql", "SELECT name FROM users WHERE "
                              "name = 'Ann' ORDER BY nope", "--json"],
                             monkeypatch, root)
    assert code == 3 and "the query couldn't run" in err
    blob += out + err
    for value in PII_VALUES:
        assert value not in blob, value
    evidence = (root / ".truequery" / "evidence.jsonl").read_text(encoding="utf-8")
    for value in PII_VALUES:
        assert value not in evidence


def _comparable(doc):
    return [(c["rule"], c["status"], {k: v for k, v in c["metrics"].items()
                                      if k != "duration_ms"})
            for c in doc["result_checks"]]


@pytest.mark.parametrize("sql,extra", [
    (FANOUT_SQL, []),
    ("SELECT u.id, COUNT(o.id) AS n FROM users u LEFT JOIN orders o "
     "ON o.user_id = u.id GROUP BY u.id", ["--grain", "id"]),
    ("SELECT status, COUNT(*) AS n FROM orders WHERE status = 'refunded' "
     "GROUP BY status", []),
    ("SELECT user_id, discount_code FROM orders", ["--grain", "user_id"]),
    ("SELECT SUM(amount) AS total FROM orders WHERE status = 'Paid!'", []),
])
def test_same_query_same_findings_as_sqlite_and_duckdb(tmp_path, monkeypatch,
                                                       shop, sql, extra):
    pytest.importorskip("duckdb")
    local = make_shop(tmp_path / "local")
    my = project(tmp_path, monkeypatch, shop)
    results = {}
    for name, root, conn in (("duck", local, "duck"), ("lite", local, "lite"),
                             ("my", my, "shop_my")):
        code, doc, err = q(root, monkeypatch, sql, "--connection", conn, *extra)
        assert doc is not None, err
        results[name] = (code, _comparable(doc))
    assert results["duck"] == results["lite"] == results["my"], results


# -- --reconcile, --metric, reconciles_with ------------------------------------

def test_reconcile(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    (root / "models").mkdir()
    (root / "models" / "paid.sql").write_text(
        "SELECT id, user_id, amount FROM orders WHERE status = 'paid';\n")
    code, out, err = run_cli(["verify", "--reconcile", f"{shop.db}.orders",
                              "orders", "--keys", "id", "--measures", "amount",
                              "--expect", "equal", "--json"], monkeypatch, root)
    doc = json.loads(out)
    assert code == 0 and doc["status"] == "pass", err
    assert doc["dialect"] == "mysql"
    code, out, _ = run_cli(["verify", "--reconcile", "orders", "models/paid.sql",
                            "--keys", "id", "--measures", "amount", "--expect",
                            "equal", "--json"], monkeypatch, root)
    doc = json.loads(out)
    assert code == 1 and doc["examples"] == {"left": [[104], [106]]}
    assert doc["metrics"]["totals_equal"] == {"amount": False}


def test_metric(tmp_path, monkeypatch, shop):
    from test_result_metric import add_metrics, metric_check
    root = project(tmp_path, monkeypatch, shop)
    add_metrics(root)
    code, f, err = metric_check(root, monkeypatch, FANOUT_SQL, "revenue")
    assert code == 1 and f["status"] == "fail", err
    assert "gives 45,800" in f["why"] and "gives 23,800" in f["why"]
    _, f, _ = metric_check(root, monkeypatch,
                           f"SELECT SUM(amount) AS revenue FROM {shop.db}.orders "
                           "WHERE status = 'paid'", "revenue")
    assert f["status"] == "pass"
    _, f, _ = metric_check(root, monkeypatch,
                           "SELECT user_id, SUM(amount) AS revenue_by_user FROM "
                           "orders WHERE status = 'paid' GROUP BY user_id",
                           "revenue_by_user")
    assert f["status"] == "pass", f


def test_declared_reconciles_with(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    (root / "contracts").mkdir()
    (root / "contracts" / "order_summary.yaml").write_text(
        "version: 2\ndataset: order_summary\ngrain: one row per order\n"
        "keys: [id]\nreconciles_with:\n"
        "  - {against: orders, relation: equal, measures: [amount]}\n",
        encoding="utf-8")
    (root / "models").mkdir()
    for sql, want in (("SELECT id, amount FROM orders", "pass"),
                      ("SELECT id, amount FROM orders WHERE status = 'paid'", "fail")):
        (root / "models" / "order_summary.sql").write_text(sql + "\n")
        code, out, err = run_cli(["verify", "--query", "models/order_summary.sql",
                                  "--json"], monkeypatch, root)
        (rec,) = by_rule(json.loads(out), "result/row-reconciliation")
        assert rec["status"] == want, (sql, rec, err)


# -- context and MCP --------------------------------------------------------------

def test_context_on_mysql(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    code, out, _ = run_cli(["context"], monkeypatch, root)
    assert code == 0
    assert "CONNECTION: shop_my (mysql)" in out
    assert "EVIDENCE_AVAILABLE: file, data" in out
    (line,) = [ln for ln in out.splitlines() if ln.startswith("TABLES on")]
    assert line.startswith("TABLES on shop_my (mysql): ")
    assert f"{shop.db}.orders(id int key, user_id int" in line
    for value in PII_VALUES:
        assert value not in out


@pytest.mark.parametrize("who,env,expect", [
    ("defrole", True, "not read: the user can do more than read its data, so TrueQuery won't use it"),
    ("ro", False, f"not read: the environment variable {ENV} isn't set"),
])
def test_context_never_fails(tmp_path, monkeypatch, shop, who, env, expect):
    root = project(tmp_path, monkeypatch, shop, who=who)
    if not env:
        monkeypatch.delenv(ENV)
    code, out, _ = run_cli(["context"], monkeypatch, root)
    assert code == 0
    (line,) = [ln for ln in out.splitlines() if ln.startswith("TABLES on")]
    assert line.startswith("TABLES on shop_my (mysql): " + expect), line


def test_static_checks_read_backticks_as_mysql(tmp_path, monkeypatch, shop):
    """The declared kind sets the dialect for the static checks too."""
    root = project(tmp_path, monkeypatch, shop)
    (root / "q.sql").write_text("SELECT `o`.`id` FROM `orders` `o` LIMIT 5, 10;\n")
    code, out, err = run_cli(["review", "q.sql"], monkeypatch, root)
    assert "could not parse" not in out + err


def _call(root, name, arguments):
    from truequery import mcp_server
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
    res = resp["result"]
    return res["content"][0]["text"], res["isError"]


def test_mcp_tools_on_mysql(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    text, is_error = _call(root, "truequery_verify_query", {"sql": FANOUT_SQL})
    assert not is_error and text.startswith("findings reported")
    assert "7 joined rows for 4 distinct orders (id)" in text
    assert "run read-only on shop_my (mysql)" in text
    monkeypatch.chdir(root)
    assert cli.main(["init", "--from-db", "shop_my", "--tables", "orders"]) == 0
    text, is_error = _call(root, "truequery_verify_schema", {"connection": "shop_my"})
    assert not is_error and text.splitlines()[0] == (
        "no differences: every table compared matches its contract")
    text, is_error = _call(root, "truequery_verify", {})
    assert not is_error and "connection shop_my" in text
    # The DSN comes from the server's environment; without it, nothing runs.
    monkeypatch.delenv(ENV)
    text, is_error = _call(root, "truequery_verify_query", {"sql": "SELECT 1 AS x"})
    assert is_error and f"{ENV} isn't set" in text


def test_mcp_refuses_a_write_user(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop, who="nested")
    for tool, args in (("truequery_verify_query", {"sql": "SELECT 1 AS x"}),
                       ("truequery_verify_reconcile", {"left": "orders",
                                                       "right": "orders"})):
        text, is_error = _call(root, tool, args)
        assert is_error, tool
        assert text.splitlines()[0] == (
            "not run: the connection's user can do more than read its data, "
            "so TrueQuery won't use it: give the user the fix below; don't "
            "change DATA.md or their config yourself: tell the user"), tool
        assert "GRANT SELECT, SHOW VIEW ON" in text and "through its roles" in text


# -- the owner's decisions: built-in functions only, MySQL's comparison ----------

def test_only_builtin_functions_run(tmp_path, monkeypatch, shop, isolated_home):
    """A stored function named like a built-in doesn't change what an
    unquoted call runs (the built-in); any other function is refused before
    the server sees it, unless the owner's own config names it."""
    shop.run_admin([
        f"CREATE FUNCTION {shop.db}.`upper`(x VARCHAR(10)) RETURNS VARCHAR(10) "
        "DETERMINISTIC RETURN 'SHADOW'",
        f"CREATE FUNCTION {shop.db}.tq_fn(x INT) RETURNS INT DETERMINISTIC RETURN x"])
    try:
        root = project(tmp_path, monkeypatch, shop)
        code, out, err = run_cli(["verify", "--sql", "SELECT UPPER('a') AS u"],
                                 monkeypatch, root)
        assert code == 0 and "SHADOW" not in out, (out, err)
        for sql, words in (
                ("SELECT tq_fn(1) AS x", "the query calls tq_fn(), which isn't "
                 "one of MySQL's built-in functions, so TrueQuery won't run it"),
                ("SELECT `upper`('a') AS u", "in backticks"),
                ("SELECT upper ('a') AS u, sum (id) AS s FROM orders",
                 "a space between sum and its parenthesis"),
                (f"SELECT {shop.db}.tq_fn(1) AS x", "stored function call")):
            code, out, err = run_cli(["verify", "--sql", sql], monkeypatch, root)
            assert code == 2 and "not run" in err and words in err, (sql, err)
        text, is_error = _call(root, "truequery_verify_query",
                               {"sql": "SELECT tq_fn(1) AS x"})
        assert is_error and "isn't one of MySQL's built-in functions" in text
        assert f"mysql_functions in {settings.user_config_label()}" in text
        # The owner trusts it: the gate lets it through, and the server
        # decides (this read-only user may not EXECUTE it).
        cfg = isolated_home / ".config" / "truequery" / "config.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("mysql_functions: [tq_fn]\n", encoding="utf-8")
        code, out, err = run_cli(["verify", "--sql", "SELECT tq_fn(1) AS x"],
                                 monkeypatch, root)
        assert code != 2 and "built-in functions" not in err, (out, err)
    finally:
        shop.run_admin([f"DROP FUNCTION {shop.db}.`upper`",
                        f"DROP FUNCTION {shop.db}.tq_fn"])


def test_text_comparison_follows_the_server(tmp_path, monkeypatch, shop):
    """MySQL compares text without case by default: `status = 'Paid'` finds
    the 'paid' rows, so it's no finding and the answer isn't empty. On a
    utf8mb4_bin column 'Paid' really matches nothing: a finding. The grain
    check counts 'Paid' and 'paid' as one key, as the server does."""
    root = project(tmp_path, monkeypatch, shop)
    code, doc, err = q(root, monkeypatch,
                       "SELECT COUNT(*) AS n FROM orders WHERE status = 'Paid'",
                       "--rows")
    (v,) = by_rule(doc, "result/value-not-in-column")
    assert v["status"] == "pass", (v, err)
    assert doc["rows"][0][0] > 0
    assert not [c for c in doc["result_checks"] if c["status"] == "fail"], doc
    shop.run_admin([
        f"CREATE TABLE {shop.db}.status_bin (id INT PRIMARY KEY, status "
        "VARCHAR(20) COLLATE utf8mb4_bin NOT NULL)",
        f"INSERT INTO {shop.db}.status_bin VALUES (1, 'paid'), (2, 'failed')",
        f"CREATE TABLE {shop.db}.case_keys (k VARCHAR(10) NOT NULL)",
        f"INSERT INTO {shop.db}.case_keys VALUES ('Paid'), ('paid'), ('lost')"])
    try:
        code, doc, err = q(root, monkeypatch,
                           "SELECT id FROM status_bin WHERE status = 'Paid'")
        (v,) = by_rule(doc, "result/value-not-in-column")
        assert code == 1 and v["status"] == "fail", (v, err)
        assert v["metrics"]["case_only"] is True
        code, doc, err = q(root, monkeypatch, "SELECT k FROM case_keys",
                           "--grain", "k")
        (g,) = by_rule(doc, "result/duplicate-output-grain")
        assert code == 1 and g["status"] == "fail", (g, err)
        assert g["metrics"]["duplicate_tuples"] == 1
    finally:
        shop.run_admin([f"DROP TABLE {shop.db}.status_bin",
                        f"DROP TABLE {shop.db}.case_keys"])


def test_data_md_allow_write_role_is_refused_before_connecting(
        capsys, tmp_path, monkeypatch, shop):
    """`allow_write_role: true` in DATA.md no longer lets a user that can
    write through; another connection's entry in the user config doesn't
    either."""
    root = project(tmp_path, monkeypatch, shop, who="defrole",
                   conn_extra=", allow_write_role: true")
    code, out, err = tq(capsys, root, "verify", "--sql", "SELECT 1 AS x")
    assert code == 2 and out == ""
    assert ("allow_write_role in DATA.md is no longer read, because DATA.md "
            "is shared with the project") in err
    root2 = project(tmp_path / "p2", monkeypatch, shop, who="defrole")
    userconfig.allow_write_role_for(root2, "other_my")
    code, out, err = tq(capsys, root2, "verify", "--sql", "SELECT 1 AS x")
    assert code == 2
    assert "the user can do more than read its data" in err
