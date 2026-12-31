"""`truequery_verify_query` and `truequery_verify_schema` over MCP: the
CLI's text, the first line, isError only when nothing ran, the root jail,
and the same checks on DuckDB and on Postgres (TRUEQUERY_TEST_PG_DSN)."""

from __future__ import annotations

import pytest

from resultcheck_shop import S, make_shop
from truequery import mcp_server

pytest.importorskip("duckdb")
FANOUT_SQL = ("SELECT SUM(o.amount) AS revenue FROM orders o "
              "JOIN order_items i ON i.order_id = o.id WHERE o.status = 'paid'")
USERS_CONTRACT = (
    "version: 2\ndataset: users\ntable: users\nkeys: [id]\ngrain: one row per user\n"
    "columns:\n  id: {type: integer}\n  name: {type: string, pii: true}\n"
    "  country: {type: string}\n  signup_local: {type: string, pii: true}\n"
    "  active: {type: integer}\n")


def call(root, name, arguments):
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
    res = resp["result"]
    return res["content"][0]["text"], res["isError"]


@pytest.fixture
def duck(tmp_path):
    root = make_shop(tmp_path / "duck")
    (root / "contracts").mkdir()
    (root / "contracts" / "users.yaml").write_text(USERS_CONTRACT, encoding="utf-8")
    return root


def test_fanout_over_mcp(duck):
    text, is_error = call(duck, "truequery_verify_query", {"sql": FANOUT_SQL})
    first = text.splitlines()[0]
    assert not is_error
    assert first == "findings reported: the query ran; see the findings and the receipt below"
    assert "[result/join-fanout] orders rows repeat after the join" in text
    assert "Result: 1 row" in text and "45800" in text
    assert "TrueQuery receipt" in text


def test_path_and_pii_over_mcp(duck):
    (duck / "q.sql").write_text("SELECT u.name AS who, country FROM users u\n",
                                encoding="utf-8")
    text, is_error = call(duck, "truequery_verify_query",
                          {"path": "q.sql", "grain": "who"})
    assert not is_error and "<pii>" in text
    for value in [u[1] for u in S.USERS]:
        assert value not in text


def test_nothing_checked_and_partial(duck):
    text, is_error = call(duck, "truequery_verify_query",
                          {"sql": "SELECT id FROM orders WHERE 1 = 0",
                           "allow_empty": True})
    assert not is_error
    assert text.splitlines()[0].startswith("nothing checked: the query ran")
    assert "allow_empty was passed" in text and "--allow-empty" not in text
    text, _ = call(duck, "truequery_verify_query",
                   {"sql": "SELECT id, user_id FROM orders"})
    assert text.splitlines()[0] == ("no result findings by the checks that ran; "
                                    "not everything checked: see Not checked below")
    # CLI flags are reworded as MCP arguments
    assert "pass grain, or dataset" in text and "--grain" not in text


def test_cap_reached_first_line(duck):
    for n in (1, 2, 3):
        sql = FANOUT_SQL + f" AND o.id > {-n}"
        text, is_error = call(duck, "truequery_verify_query",
                              {"sql": sql, "target": "rev"})
    assert not is_error
    assert text.splitlines()[0].startswith("retry cap reached (3/3)")


@pytest.mark.parametrize("arguments,expect", [
    ({"path": "../outside.sql"}, "outside"),
    ({"path": "q.sql", "sql": "SELECT 1"}, "not both"),
    ({}, "not both"),
    ({"sql": "SELECT 1", "allow_result": ["result/join-fanout"]},
     "unknown argument: allow_result"),
    ({"sql": "SELECT 1", "connection": "--help"}, "isn't a valid connection"),
    ({"sql": "SELECT 1", "grain": "a; DROP"}, "isn't a valid grain"),
    ({"path": "missing.sql"}, "no such file"),
])
def test_bad_arguments(duck, arguments, expect):
    (duck / "q.sql").write_text("SELECT 1 AS x\n", encoding="utf-8")
    text, is_error = call(duck, "truequery_verify_query", arguments)
    assert is_error and expect in text, text


def test_refused_and_unknown_connection_are_errors(duck):
    text, is_error = call(duck, "truequery_verify_query",
                          {"sql": "DELETE FROM orders"})
    assert is_error and text.splitlines()[0].startswith("not run: invalid input")
    assert "not run" in text
    text, is_error = call(duck, "truequery_verify_query",
                          {"sql": "SELECT 1", "connection": "nope"})
    assert is_error and "no connection named nope" in text
    # a leading "-" in the SQL stays text, never a flag
    text, is_error = call(duck, "truequery_verify_query", {"sql": "-- c\nSELECT 1 AS x"})
    assert not is_error and "Result: 1 row" in text


def test_schema_tool_nothing_compared(duck):
    text, is_error = call(duck, "truequery_verify_schema", {})
    assert not is_error
    assert text.splitlines()[0] == ("nothing checked: no contract names a "
                                    "database connection (location.connection)")


# -- Postgres ---------------------------------------------------------------------
ENV = "TQ_SHOP_DSN"


@pytest.fixture(scope="module")
def pg():
    import pg_shop
    s = pg_shop.Shop()
    s.run_admin([f'ALTER DATABASE "{s.db}" SET search_path = shop'])
    yield s
    s.drop()


def pg_project(tmp_path, monkeypatch, pg, who="ro"):
    monkeypatch.setenv(ENV, pg.dsn(who))
    root = tmp_path / "pg"
    root.mkdir()
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        f"  shop_pg: {{kind: postgres, dsn_env: {ENV}}}\n"
        "default_connection: shop_pg\n```\n", encoding="utf-8")
    return root


def test_postgres_query_over_mcp(tmp_path, monkeypatch, pg):
    root = pg_project(tmp_path, monkeypatch, pg)
    text, is_error = call(root, "truequery_verify_query", {"sql": FANOUT_SQL})
    assert not is_error and text.startswith("findings reported")
    assert "7 joined rows for 4 distinct orders (id)" in text
    assert "run read-only on shop_pg (postgres)" in text


@pytest.mark.parametrize("who,what", [("member", "can write"),
                                      ("createrole", "can do more than read")])
def test_postgres_refused_role_over_mcp(tmp_path, monkeypatch, pg, who, what):
    root = pg_project(tmp_path, monkeypatch, pg, who=who)
    for tool, args in (("truequery_verify_query", {"sql": "SELECT 1 AS x"}),
                       ("truequery_verify_schema", {})):
        if tool == "truequery_verify_schema":
            (root / "contracts").mkdir(exist_ok=True)
            (root / "contracts" / "orders.yaml").write_text(
                "version: 2\ndataset: orders\nkind: table\nlocation: "
                "{connection: shop_pg, relation: shop.orders}\ngrain: one row "
                "per order\nkeys: [id]\ncolumns:\n  id: {type: integer}\n",
                encoding="utf-8")
        text, is_error = call(root, tool, args)
        assert is_error, tool
        assert text.splitlines()[0] == (
            f"not run: the connection's role {what}, so TrueQuery won't use "
            "it: give the user the fix below; don't change DATA.md or their "
            "config yourself: tell the user"), tool
        assert "GRANT SELECT" in text


def test_postgres_schema_over_mcp(tmp_path, monkeypatch, pg):
    from truequery import cli
    root = pg_project(tmp_path, monkeypatch, pg)
    monkeypatch.chdir(root)
    assert cli.main(["init", "--from-db", "shop_pg", "--schema", "shop",
                     "--tables", "orders"]) == 0
    text, is_error = call(root, "truequery_verify_schema", {"connection": "shop_pg"})
    assert not is_error
    assert text.splitlines()[0] == ("no differences: every table compared "
                                    "matches its contract")
    # the DSN came from the server's environment; without it, nothing runs
    monkeypatch.delenv(ENV)
    text, is_error = call(root, "truequery_verify_query", {"sql": "SELECT 1 AS x"})
    assert is_error and "TQ_SHOP_DSN isn't set" in text


# -- truequery_verify_reconcile ---------------------------------------------------
def test_reconcile_over_mcp(duck):
    (duck / "paid.sql").write_text(
        "SELECT id, amount FROM orders WHERE status = 'paid'\n", encoding="utf-8")
    text, is_error = call(duck, "truequery_verify_reconcile",
                          {"left": "orders", "right": "paid.sql", "keys": "id",
                           "measures": "amount", "expect": "equal"})
    assert not is_error
    assert text.splitlines()[0] == ("expectation failed: the two sides differ "
                                    "as shown below")
    assert "Only on the left (id; 2 keys): 104; 106" in text
    text, is_error = call(duck, "truequery_verify_reconcile",
                          {"left": "paid.sql", "right": "orders", "keys": "id",
                           "expect": "subset"})
    assert not is_error and text.startswith("as expected:")
    text, is_error = call(duck, "truequery_verify_reconcile",
                          {"left": "orders", "right": "paid.sql"})
    assert not is_error and text.startswith("compared: a summary only")
    assert "--" not in text  # CLI flags reworded as MCP arguments


@pytest.mark.parametrize("args", [
    {"left": "../outside.sql", "right": "orders"},
    {"left": "orders; DROP TABLE x", "right": "orders"},
    {"left": "-x", "right": "orders"},
    {"left": "orders"},
    {"left": "orders", "right": "orders", "keys": "id) OR (1"},
    {"left": "orders", "right": "orders", "expect": "maybe"},
    {"left": "orders", "right": "orders", "grain": "id"},
])
def test_reconcile_over_mcp_refuses_bad_arguments(duck, args):
    (duck.parent / "outside.sql").write_text("SELECT 1 AS id", encoding="utf-8")
    text, is_error = call(duck, "truequery_verify_reconcile", args)
    assert is_error


def test_reconcile_annotations():
    spec = next(t for t in mcp_server.TOOL_SPECS
                if t["name"] == "truequery_verify_reconcile")
    assert spec["inputSchema"]["required"] == ["left", "right"]
    assert "truequery_verify_reconcile" in mcp_server._DATABASE_TOOLS
