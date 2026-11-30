"""`truequery verify --reconcile` (`result/row-reconciliation`) on the
fixture shop: SQLite, DuckDB and Postgres (TRUEQUERY_TEST_PG_DSN)."""

from __future__ import annotations

import json

import pytest

import pg_shop
from resultcheck_shop import S, make_shop, run_cli

PAID = "SELECT id, user_id, amount FROM orders WHERE status = 'paid';\n"
SLOW = {
    "duck": "SELECT a.range AS id FROM range(1000000000000) a",
    "lite": ("WITH RECURSIVE c(id) AS (SELECT 1 UNION ALL SELECT id + 1 FROM c "
             "WHERE id < 1000000000) SELECT id FROM c"),
}
USERS_PII = (
    "version: 2\ndataset: users\ntable: users\nkeys: [id]\ngrain: one row per user\n"
    "columns:\n  id: {type: integer, pii: true}\n  name: {type: string, pii: true}\n")


def total(rows, status=None):
    return sum(r[2] for r in rows if status is None or r[3] == status)


@pytest.fixture
def shop(tmp_path):
    root = make_shop(tmp_path)
    (root / "models").mkdir()
    (root / "models" / "paid.sql").write_text(PAID, encoding="utf-8")
    return root


def rec(root, monkeypatch, *argv):
    code, out, err = run_cli(["verify", "--reconcile", *argv, "--json"],
                             monkeypatch, root)
    return code, (json.loads(out) if out.strip() else None), err


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_equal_tables(shop, monkeypatch, conn):
    code, doc, _ = rec(shop, monkeypatch, "orders", "orders", "--keys", "id",
                       "--measures", "amount", "--expect", "equal",
                       "--connection", conn)
    assert code == 0 and doc["status"] == "pass" and doc["severity"] == "error"
    m = doc["metrics"]
    assert (m["left_rows"], m["right_rows"]) == (6, 6)
    assert (m["left_only"], m["right_only"]) == (0, 0)
    assert m["totals_equal"] == {"amount": True}
    assert doc["totals"]["amount"] == [total(S.ORDERS)] * 2


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_subset_holds_and_equal_fails(shop, monkeypatch, conn):
    code, doc, _ = rec(shop, monkeypatch, "models/paid.sql", "orders", "--keys",
                       "id", "--expect", "subset", "--connection", conn)
    assert code == 0 and doc["status"] == "pass"
    assert doc["metrics"]["right_only"] == 2
    code, doc, _ = rec(shop, monkeypatch, "orders", "models/paid.sql", "--keys",
                       "id", "--measures", "amount", "--expect", "subset",
                       "--connection", conn)
    assert code == 1 and doc["status"] == "fail"
    assert "2 keys on the left are not on the right" in doc["why"]


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_one_sided_keys_and_examples(shop, monkeypatch, conn):
    code, out, _ = run_cli(["verify", "--reconcile", "orders", "models/paid.sql",
                            "--keys", "id", "--measures", "amount", "--expect",
                            "equal", "--connection", conn], monkeypatch, shop)
    assert code == 1
    assert ("orders vs models/paid.sql [result/row-reconciliation] expected equal, "
            "but the row counts differ (6 vs 4); 2 keys only on the left; the "
            "amount total differs") in out
    assert "Only on the left (id; 2 keys): 104; 106" in out
    assert "\nReconciled   orders vs models/paid.sql: 6 rows on the left" in out
    assert "\nFound        1 error (result/row-reconciliation" in out
    # the evidence keeps counts, never the totals or the keys
    ev = (shop / ".truequery" / "evidence.jsonl").read_text(encoding="utf-8")
    record = json.loads(ev.splitlines()[-1])
    assert record["kind"] == "reconcile" and record["metrics"]["left_only"] == 2
    assert record["metrics"]["totals_equal"] == {"amount": False}
    for value in ("104", "106", str(total(S.ORDERS)), str(total(S.ORDERS, "paid"))):
        assert value not in ev


def test_no_expectation_is_a_summary(shop, monkeypatch):
    code, out, _ = run_cli(["verify", "--reconcile", "orders", "models/paid.sql"],
                           monkeypatch, shop)
    assert code == 0
    assert "no expectation declared" in out and "\nFound" not in out
    assert ("Not checked  result/row-reconciliation on orders vs models/paid.sql: "
            "key overlap: no --keys given, so only the row counts were compared"
            ) in out


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_a_total_that_differs(shop, monkeypatch, conn):
    (shop / "models" / "net.sql").write_text(
        "SELECT id, amount - 1 AS amount FROM orders", encoding="utf-8")
    code, doc, _ = rec(shop, monkeypatch, "orders", "models/net.sql", "--keys", "id",
                       "--measures", "amount", "--expect", "equal",
                       "--connection", conn)
    assert code == 1 and doc["why"] == "expected equal, but the amount total differs"
    assert doc["metrics"]["left_only"] == 0 and doc["metrics"]["right_only"] == 0


def test_pii_keys_show_no_examples(shop, monkeypatch):
    (shop / "contracts").mkdir()
    (shop / "contracts" / "users.yaml").write_text(USERS_PII, encoding="utf-8")
    (shop / "models" / "active.sql").write_text(
        "SELECT id FROM users WHERE active = 1", encoding="utf-8")
    code, out, _ = run_cli(["verify", "--reconcile", "users", "models/active.sql",
                            "--keys", "id"], monkeypatch, shop)
    assert code == 0
    assert "examples not shown: a key column is personal data (pii)" in out
    assert "Only on the left" not in out


@pytest.mark.parametrize("conn", ["duck", "lite"])
def test_timeout(shop, monkeypatch, conn):
    text = (shop / "DATA.md").read_text(encoding="utf-8")
    (shop / "DATA.md").write_text(text.replace(
        "default_connection: duck\n",
        "default_connection: duck\nverify_query: {timeout_ms: 200}\n"),
        encoding="utf-8")
    (shop / "models" / "slow.sql").write_text(SLOW[conn], encoding="utf-8")
    code, out, err = run_cli(["verify", "--reconcile", "models/slow.sql", "orders",
                              "--keys", "id", "--connection", conn],
                             monkeypatch, shop)
    assert code == 3 and out == "" and "not reconciled" in err and "200 ms" in err


def test_refusals(shop, monkeypatch, tmp_path):
    (shop / "models" / "del.sql").write_text("DELETE FROM orders", encoding="utf-8")
    code, _, err = run_cli(["verify", "--reconcile", "models/del.sql", "orders"],
                           monkeypatch, shop)
    assert code == 2 and "not run: models/del.sql" in err
    outside = tmp_path.parent / f"{tmp_path.name}-outside.sql"
    outside.write_text("SELECT 1 AS id", encoding="utf-8")
    code, _, err = run_cli(["verify", "--reconcile", str(outside), "orders"],
                           monkeypatch, shop)
    assert code == 2 and "outside the project" in err
    for bad in ("orders; DROP TABLE x", "1abc", "a.b.c.d"):
        code, _, err = run_cli(["verify", "--reconcile", bad, "orders"],
                               monkeypatch, shop)
        assert code == 2 and "neither a .sql file nor a table name" in err
    code, _, err = run_cli(["verify", "--reconcile", "orders", "orders", "--keys",
                            "id) OR (1=1"], monkeypatch, shop)
    assert code == 2 and "plain column names" in err
    code, _, err = run_cli(["verify", "--reconcile", "orders", "orders",
                            "--grain", "id"], monkeypatch, shop)
    assert code == 2 and "--grain doesn't go with --reconcile" in err
    (shop / "models" / "j.sql").write_text("SELECT * FROM {{ ref('x') }}",
                                           encoding="utf-8")
    code, _, err = run_cli(["verify", "--reconcile", "models/j.sql", "orders"],
                           monkeypatch, shop)
    assert code == 2 and "Jinja" in err


# -- Postgres -------------------------------------------------------------------
ENV = "TQ_RECON_DSN"


@pytest.fixture(scope="module")
def pg():
    s = pg_shop.Shop()
    s.run_admin([f'ALTER DATABASE "{s.db}" SET search_path = shop'])
    yield s
    s.drop()


def pg_project(tmp_path, monkeypatch, pg, who="ro", extra=""):
    monkeypatch.setenv(ENV, pg.dsn(who))
    root = tmp_path / "pgproj"
    (root / "models").mkdir(parents=True, exist_ok=True)
    (root / "models" / "paid.sql").write_text(PAID, encoding="utf-8")
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        f"  shop_pg: {{kind: postgres, dsn_env: {ENV}}}\n"
        f"default_connection: shop_pg\n{extra}```\n", encoding="utf-8")
    return root


def test_postgres_equal_subset_one_sided_and_totals(tmp_path, monkeypatch, pg):
    root = pg_project(tmp_path, monkeypatch, pg)
    code, doc, err = rec(root, monkeypatch, "shop.orders", "orders", "--keys", "id",
                         "--measures", "amount", "--expect", "equal")
    assert code == 0 and doc["status"] == "pass", err
    assert doc["dialect"] == "postgres"
    assert doc["totals"]["amount"] == [total(S.ORDERS)] * 2
    code, doc, _ = rec(root, monkeypatch, "models/paid.sql", "shop.orders",
                       "--keys", "id", "--expect", "subset")
    assert code == 0 and doc["metrics"]["right_only"] == 2
    code, doc, _ = rec(root, monkeypatch, "shop.orders", "models/paid.sql",
                       "--keys", "id", "--measures", "amount", "--expect", "equal")
    assert code == 1 and doc["examples"] == {"left": [[104], [106]]}
    assert doc["metrics"]["totals_equal"] == {"amount": False}
    # every query ran inside the one read-only transaction, under the caps
    assert all(q["purpose"].startswith("result/row-reconciliation")
               for q in doc["queries"])


@pytest.mark.parametrize("who", ["super", "member"])
def test_postgres_refused_role(tmp_path, monkeypatch, pg, who):
    root = pg_project(tmp_path, monkeypatch, pg, who=who)
    code, out, err = run_cli(["verify", "--reconcile", "orders", "orders"],
                             monkeypatch, root)
    assert code == 2 and out == ""
    assert "the role can write, so TrueQuery won't use it" in err


def test_postgres_timeout(tmp_path, monkeypatch, pg):
    root = pg_project(tmp_path, monkeypatch, pg,
                      extra="verify_query: {timeout_ms: 200}\n")
    (root / "models" / "slow.sql").write_text(
        "SELECT a AS id FROM generate_series(1, 20000) a, generate_series(1, 20000) b",
        encoding="utf-8")
    code, _, err = run_cli(["verify", "--reconcile", "models/slow.sql", "orders"],
                           monkeypatch, root)
    assert code == 3 and "200 ms" in err
