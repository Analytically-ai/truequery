"""The local adapters (SQLite, DuckDB) on the fixture shop: answers match
the seed, rows are capped, time limits hold, errors carry no values, the
catalog is read without a scan, and the file is never changed."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sqlite3
from pathlib import Path

import pytest

from truequery import adapters
from truequery.adapters import errors
from truequery.adapters.base import QueryResult, RoleCheckResult, TableMeta

SEED_PATH = Path(__file__).parent / "fixtures" / "db" / "shop_seed.py"
_spec = importlib.util.spec_from_file_location("shop_seed", SEED_PATH)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
EXPECTED = S.expected()

REVENUE = "SELECT sum(amount) FROM orders WHERE status = 'paid'"
FANNED = ("SELECT sum(o.amount) FROM orders o JOIN order_items i "
          "ON i.order_id = o.id WHERE o.status = 'paid'")
LEFT_JOIN = "SELECT u.id, o.id FROM users u LEFT JOIN orders o ON o.user_id = u.id"

EXTRAS = [
    "CREATE TABLE accounts (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, "
    "code TEXT, region TEXT, UNIQUE (code, region))",
    "INSERT INTO accounts VALUES (1, 'alice@example.com', 'a', 'eu')",
]
DUCK_EXTRAS = [
    "CREATE TABLE events (id INTEGER PRIMARY KEY, at_utc TIMESTAMPTZ, "
    "at_local TIMESTAMP, day DATE, price DECIMAL(10, 2), ok BOOLEAN)",
]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = tmp_path_factory.mktemp("shop")
    (root / "data").mkdir()
    lite = root / "data" / "shop.sqlite"
    con = sqlite3.connect(lite)
    for stmt in S.ddl() + EXTRAS:
        con.execute(stmt)
    con.commit()
    con.close()
    duckdb = pytest.importorskip("duckdb")
    duck = root / "data" / "shop.duckdb"
    dcon = duckdb.connect(str(duck))
    for stmt in S.ddl() + EXTRAS + DUCK_EXTRAS:
        dcon.execute(stmt)
    dcon.close()
    return root


CONNECTIONS = {
    "lite": {"kind": "sqlite", "path": "data/shop.sqlite", "allow_write_role": False},
    "duck": {"kind": "duckdb", "path": "data/shop.duckdb", "allow_write_role": False},
}


@pytest.fixture(params=["lite", "duck"])
def adapter(request, shop):
    a = adapters.connect(str(shop), request.param, CONNECTIONS)
    yield a
    a.close()


def _db_file(shop, adapter) -> Path:
    return shop / CONNECTIONS[adapter.connection_name]["path"]


def test_seed_answers(adapter):
    assert adapter.execute_readonly(REVENUE).rows == ((EXPECTED["paid_revenue_cents"],),)
    assert EXPECTED["paid_revenue_cents"] == 23_800
    fanned = adapter.execute_readonly(FANNED).rows[0][0]
    assert fanned == EXPECTED["paid_revenue_cents_if_fanned_out_by_items"] == 45_800
    left = adapter.execute_readonly(LEFT_JOIN)
    assert left.row_count == EXPECTED["users_left_join_orders_rows"]
    assert left.columns == ("id", "id")


def test_result_fields(adapter):
    result = adapter.execute_readonly(REVENUE)
    assert isinstance(result, QueryResult)
    assert result.bytes_scanned is None
    assert isinstance(result.duration_ms, int) and result.duration_ms >= 0
    assert result.query_sha256 == hashlib.sha256(REVENUE.encode()).hexdigest()
    assert result.truncated is False


def test_row_cap(adapter):
    capped = adapter.execute_readonly("SELECT id FROM orders ORDER BY id", max_rows=2)
    assert capped.rows == ((101,), (102,)) and capped.truncated and capped.row_count == 2
    exact = adapter.execute_readonly("SELECT id FROM orders", max_rows=6)
    assert exact.row_count == 6 and not exact.truncated
    with pytest.raises(ValueError):
        adapter.execute_readonly("SELECT 1", max_rows=0)


def test_refused_and_file_unchanged(adapter, shop):
    path = _db_file(shop, adapter)
    before = _sha(path)
    for sql in ("DELETE FROM orders", "SELECT 1; DELETE FROM orders",
                "UPDATE orders SET amount = 0", "DROP TABLE orders",
                "PRAGMA query_only = OFF", "ATTACH DATABASE 'x.db' AS x",
                "CREATE TABLE x (a INT)"):
        with pytest.raises(errors.QueryRefused) as info:
            adapter.execute_readonly(sql)
        assert "orders" not in str(info.value)
    assert adapter.execute_readonly("SELECT count(*) FROM orders").rows == ((6,),)
    assert _sha(path) == before
    assert not os.path.exists(str(path) + "-wal")


def test_errors_are_scrubbed(adapter):
    with pytest.raises(errors.QueryFailed) as info:
        adapter.execute_readonly(
            "SELECT * FROM accounts WHERE email = 'alice@example.com' AND nope = 1")
    assert "alice" not in str(info.value)
    if adapter.dialect == "duckdb":
        with pytest.raises(errors.QueryFailed) as info:
            adapter.execute_readonly("SELECT CAST(email AS INTEGER) FROM accounts")
        assert "alice" not in str(info.value)
        assert str(info.value).startswith("ConversionException")
        assert info.value.__cause__ is None and info.value.__suppress_context__


SLOW = {
    "sqlite": ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
               "SELECT count(*) FROM c"),
    "duckdb": "SELECT count(*) FROM range(1000000000000) a",
}


def test_timeout_then_still_usable(adapter):
    with pytest.raises(errors.QueryTimeout) as info:
        adapter.execute_readonly(SLOW[adapter.dialect], timeout_ms=200)
    assert "200 ms" in str(info.value)
    assert adapter.execute_readonly(REVENUE).rows[0][0] == 23_800


def test_role_and_dry_run(adapter):
    role = adapter.check_role_readonly()
    assert isinstance(role, RoleCheckResult)
    assert role.read_only and role.how and role.problems == () and role.fix_sql == ()
    assert adapter.dry_run(REVENUE).supported is False


def test_introspect(adapter):
    metas = {m.relation: m for m in adapter.introspect_schema()}
    assert {"main.users", "main.orders", "main.order_items", "main.raw_clicks",
            "main.accounts"} <= set(metas)
    assert all(isinstance(m, TableMeta) for m in metas.values())
    orders = metas["main.orders"]
    assert orders.primary_key == ("id",)
    cols = {c.name: c for c in orders.columns}
    assert [c.name for c in orders.columns] == [
        "id", "user_id", "amount", "status", "created_at", "discount_code"]
    assert cols["id"].nullable is False and cols["id"].logical_type == "integer"
    assert cols["discount_code"].nullable is True
    assert cols["status"].logical_type == "string"
    assert metas["main.order_items"].primary_key == ("order_id", "sku")
    assert metas["main.raw_clicks"].primary_key == ()
    assert metas["main.raw_clicks"].unique_keys == ()
    assert metas["main.accounts"].unique_keys == (("code", "region"), ("email",))
    only = adapter.introspect_schema(tables=["Orders"])
    assert [m.relation for m in only] == ["main.orders"]
    assert adapter.introspect_schema(schema="nope") == []


def test_introspect_duckdb_types(shop):
    a = adapters.connect(str(shop), "duck", CONNECTIONS)
    try:
        (events,) = a.introspect_schema(tables=["main.events"])
        cols = {c.name: c for c in events.columns}
        assert cols["at_utc"].time_zone == "UTC"
        assert cols["at_utc"].logical_type == "timestamp"
        assert cols["at_local"].time_zone is None
        assert cols["at_local"].logical_type == "timestamp"
        assert cols["day"].logical_type == "date"
        assert cols["price"].logical_type == "number"
        assert cols["ok"].logical_type == "boolean"
        (users,) = a.introspect_schema(tables=["users"])
        assert users.approx_rows in (None, EXPECTED["users"])
    finally:
        a.close()


def test_sqlite_nullable_primary_key(tmp_path):
    """SQLite lets a non-INTEGER PRIMARY KEY column hold NULL; say so."""
    db = tmp_path / "k.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (code TEXT PRIMARY KEY, n INT)")
    con.execute("CREATE TABLE w (code TEXT PRIMARY KEY, n INT) WITHOUT ROWID")
    con.commit()
    con.close()
    a = adapters.connect(str(tmp_path), "k", {"k": {"kind": "sqlite", "path": "k.sqlite"}})
    try:
        metas = {m.relation: m for m in a.introspect_schema()}
        assert metas["main.t"].columns[0].nullable is True
        assert metas["main.w"].columns[0].nullable is False
    finally:
        a.close()


def test_close_is_idempotent(shop):
    a = adapters.connect(str(shop), "lite", CONNECTIONS)
    a.close()
    a.close()
    with pytest.raises(errors.AdapterError):
        a.execute_readonly("SELECT 1")


def test_connect_refuses_paths_out_and_unknown(shop, tmp_path):
    outside = tmp_path / "outside.sqlite"
    sqlite3.connect(outside).close()
    link = shop / "data" / "out.sqlite"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("no symlinks here")
    try:
        conns = {"out": {"kind": "sqlite", "path": "data/out.sqlite"},
                 "up": {"kind": "sqlite", "path": "../x.sqlite"},
                 "pg": {"kind": "postgres", "dsn_env": "TRUEQUERY_PG_DSN"}}
        for name in ("out", "up"):
            with pytest.raises(errors.AdapterError) as info:
                adapters.connect(str(shop), name, conns)
            assert "inside the project" in str(info.value)
        with pytest.raises(errors.AdapterError) as info:
            adapters.connect(str(shop), "pg", conns)
        assert "postgres" in str(info.value)
        with pytest.raises(errors.AdapterError):
            adapters.connect(str(shop), "missing", conns)
    finally:
        link.unlink()


def test_missing_file(shop):
    with pytest.raises(errors.AdapterError) as info:
        adapters.connect(str(shop), "x", {"x": {"kind": "duckdb", "path": "data/none.duckdb"}})
    assert "does not exist" in str(info.value)
