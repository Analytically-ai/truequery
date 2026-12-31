"""`verify --query` and `context` on a real Postgres (TRUEQUERY_TEST_PG_DSN):
the result checks, the role check, caps, pii masking, scrubbed errors,
schema-qualified keys, and one query giving the same findings on SQLite,
DuckDB and Postgres."""

from __future__ import annotations

import json

import pytest

import pg_shop
import userconfig
from resultcheck_shop import S, by_rule, make_shop, run_cli

ENV = "TQ_SHOP_DSN"
FANOUT_SQL = ("SELECT SUM(o.amount) AS revenue FROM orders o "
              "JOIN order_items i ON i.order_id = o.id WHERE o.status = 'paid'")
PII_VALUES = [u[1] for u in S.USERS] + [u[3] for u in S.USERS]
USERS_CONTRACT = (
    "version: 2\ndataset: users\ntable: users\nkeys: [id]\ngrain: one row per user\n"
    "columns:\n  id: {type: integer}\n  name: {type: string, pii: true}\n"
    "  country: {type: string}\n  signup_local: {type: string, pii: true}\n"
    "  active: {type: integer}\n")


@pytest.fixture(scope="module")
def shop():
    s = pg_shop.Shop()
    # A same-named table without a key in another schema: a bare `orders`
    # must resolve through the search_path (shop), never borrow from it.
    s.run_admin([
        "CREATE SCHEMA other;",
        "CREATE TABLE other.orders (id integer, amount integer, status text);",
        "INSERT INTO other.orders VALUES (1, 5, 'paid'), (1, 5, 'paid');",
    ] + [f"GRANT USAGE ON SCHEMA other TO {r}; "
         f"GRANT SELECT ON ALL TABLES IN SCHEMA other TO {r};"
         for r in s.role.values()] + [
        f'ALTER ROLE {r} IN DATABASE "{s.db}" SET search_path = shop'
        for r in s.role.values()] + [
        f'ALTER DATABASE "{s.db}" SET search_path = shop'])
    yield s
    s.drop()


def project(tmp_path, monkeypatch, shop, who="ro", extra="", conn_extra=""):
    monkeypatch.setenv(ENV, shop.dsn(who))
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        f"  shop_pg: {{kind: postgres, dsn_env: {ENV}{conn_extra}}}\n"
        f"default_connection: shop_pg\n{extra}```\n", encoding="utf-8")
    return root


def q(root, monkeypatch, sql, *extra):
    code, out, err = run_cli(["verify", "--sql", sql, *extra, "--json"],
                             monkeypatch, root)
    return code, (json.loads(out) if out.strip() else None), err


def test_fanout_fires_and_outer_join_quiet(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    code, doc, _ = q(root, monkeypatch, FANOUT_SQL)
    assert code == 1 and doc["dialect"] == "postgres"
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail"
    assert f["metrics"]["joined_rows"] == 7 and f["metrics"]["distinct_keys"] == 4
    assert f["metrics"]["key"] == ["id"]
    # the counting query ran in the same transaction and counts in the record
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


def test_schema_qualified_keys(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    qualified = FANOUT_SQL.replace("FROM orders o", "FROM shop.orders o").replace(
        "JOIN order_items", "JOIN shop.order_items")
    _, doc, _ = q(root, monkeypatch, qualified)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "fail" and f["metrics"]["table"] == "shop.orders"
    assert f["metrics"]["key"] == ["id"]
    assert f["why"].startswith("shop.orders rows repeat after the join")
    # other.orders has no key: quiet as not applicable, not shop's key
    decoy = FANOUT_SQL.replace("FROM orders o", "FROM other.orders o")
    _, doc, _ = q(root, monkeypatch, decoy)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["status"] == "not_applicable"
    assert f["why"] == "no confirmed key for other.orders"
    # a contract on the qualified name supplies the key
    (root / "contracts").mkdir()
    (root / "contracts" / "other_orders.yaml").write_text(
        "version: 2\ndataset: other.orders\ntable: other.orders\nkeys: [id]\n"
        "grain: one row per order\ncolumns:\n  id: {type: integer}\n"
        "  amount: {type: integer}\n  status: {type: string}\n", encoding="utf-8")
    _, doc, _ = q(root, monkeypatch, decoy)
    (f,) = by_rule(doc, "result/join-fanout")
    assert f["metrics"].get("key") == ["id"], f


def test_grain_empty_and_all_null(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    code, doc, _ = q(root, monkeypatch, "SELECT user_id, amount FROM orders",
                     "--grain", "user_id")
    (g,) = by_rule(doc, "result/duplicate-output-grain")
    assert code == 1 and g["status"] == "fail" and g["metrics"]["duplicate_tuples"] == 2
    grouped = ("SELECT status, COUNT(*) AS n FROM orders WHERE status = 'refunded' "
               "GROUP BY status")
    code, doc, _ = q(root, monkeypatch, grouped)
    (e,) = by_rule(doc, "result/empty-result")
    assert code == 1 and e["status"] == "fail"
    assert e["metrics"]["tables_with_rows"] == ["orders"]
    code, doc, _ = q(root, monkeypatch, "SELECT id, discount_code FROM orders")
    (n,) = by_rule(doc, "result/all-null-column")
    assert code == 1 and n["status"] == "fail"
    assert n["metrics"]["columns"] == ["discount_code"]


@pytest.mark.parametrize("who", ["super", "member", "create", "wad"])
def test_refused_role(tmp_path, monkeypatch, shop, who):
    root = project(tmp_path, monkeypatch, shop, who=who)
    code, out, err = run_cli(["verify", "--sql", "SELECT 1 AS x"], monkeypatch, root)
    assert code == 2 and out == ""
    assert "the role can write, so TrueQuery won't use it" in err
    assert "allow_write_role: {" in err and "GRANT SELECT" in err
    assert "config.yaml), not DATA.md" in err


def test_allow_write_role_warns_in_the_receipt(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop, who="super")
    userconfig.allow_write_role_for(root)
    code, out, err = run_cli(["verify", "--sql", "SELECT COUNT(*) AS n FROM orders"],
                             monkeypatch, root)
    assert code == 0, err
    assert "\nWarning      connection shop_pg uses a role that can write" in out
    assert "uses a role that can write" in err
    code, doc, _ = q(root, monkeypatch, "SELECT 1 AS x")
    assert doc["warnings"] and doc["evidence_record"]["warnings"]


def test_timeout(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop,
                   extra="verify_query: {timeout_ms: 200}\n")
    code, out, err = run_cli(
        ["verify", "--sql", "SELECT COUNT(*) AS n FROM generate_series(1, 20000) a, "
         "generate_series(1, 20000) b"], monkeypatch, root)
    assert code == 3 and "200 ms" in err


def test_row_cap(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop, extra="verify_query: {max_rows: 2}\n")
    _, doc, _ = q(root, monkeypatch, "SELECT user_id, discount_code FROM orders",
                  "--grain", "user_id")
    assert doc["row_count"] == 2 and doc["evidence_record"]["truncated"] is True
    (g,) = by_rule(doc, "result/duplicate-output-grain")
    assert g["status"] == "fail" and g["metrics"]["duplicate_tuples"] == 2


def test_pii_masked_and_errors_scrubbed(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    (root / "contracts").mkdir()
    (root / "contracts" / "users.yaml").write_text(USERS_CONTRACT, encoding="utf-8")
    code, out, err = run_cli(["verify", "--sql", "SELECT u.name AS who, country "
                              "FROM users u"], monkeypatch, root)
    assert code == 0 and "<pii>" in out and "DE" in out
    blob = out + err
    code, out, err = run_cli(["verify", "--sql",
                              "SELECT CAST(name AS integer) AS n FROM users"],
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
])
def test_same_query_same_findings_on_three_engines(tmp_path, monkeypatch, shop,
                                                   sql, extra):
    local = make_shop(tmp_path / "local")
    pg = project(tmp_path, monkeypatch, shop)
    results = {}
    for name, root, conn in (("duck", local, "duck"), ("lite", local, "lite"),
                             ("pg", pg, "shop_pg")):
        code, doc, err = q(root, monkeypatch, sql, "--connection", conn, *extra)
        assert doc is not None, err
        results[name] = (code, _comparable(doc))
    assert results["duck"] == results["lite"] == results["pg"], results


def test_context_on_postgres(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    code, out, _ = run_cli(["context"], monkeypatch, root)
    assert code == 0
    assert "CONNECTION: shop_pg (postgres)" in out
    assert "EVIDENCE_AVAILABLE: file, data" in out
    (line,) = [l for l in out.splitlines() if l.startswith("TABLES on")]
    assert line.startswith("TABLES on shop_pg (postgres): ")
    assert "shop.orders(id integer key, user_id integer" in line
    assert "other.orders(id integer, amount integer, status text)" in line
    for value in PII_VALUES:
        assert value not in out


@pytest.mark.parametrize("who,env,expect", [
    ("member", True, "not read: the role can write, so TrueQuery won't use it; "
                     "run `truequery verify --schema` for the fix and give it "
                     "to the user (don't change DATA.md or their config "
                     "yourself)"),
    ("createrole", True, "not read: the role can do more than read, so "
                         "TrueQuery won't use it; run `truequery verify "
                         "--schema` for the fix and give it to the user "
                         "(don't change DATA.md or their config yourself)"),
    ("ro", False, "not read: the environment variable TQ_SHOP_DSN isn't set"),
])
def test_context_on_postgres_never_fails(tmp_path, monkeypatch, shop, who, env,
                                         expect):
    root = project(tmp_path, monkeypatch, shop, who=who)
    if not env:
        monkeypatch.delenv(ENV)
    code, out, _ = run_cli(["context"], monkeypatch, root)
    assert code == 0
    (line,) = [l for l in out.splitlines() if l.startswith("TABLES on")]
    assert line.startswith("TABLES on shop_pg (postgres): " + expect), line


def test_context_unreachable_server(tmp_path, monkeypatch, shop):
    root = project(tmp_path, monkeypatch, shop)
    monkeypatch.setenv(ENV, "postgresql://nobody@127.0.0.1:1/none?connect_timeout=2")
    code, out, _ = run_cli(["context"], monkeypatch, root)
    assert code == 0
    (line,) = [l for l in out.splitlines() if l.startswith("TABLES on")]
    assert line.startswith("TABLES on shop_pg (postgres): not read: can't connect")
    assert "nobody" not in line
