"""The Postgres adapter against a real Postgres (TRUEQUERY_TEST_PG_DSN):
the role check on every connect, the read-only session, the gate,
timeouts and scrubbed errors. Plus dbt_profiles.py (no Postgres needed)."""

from __future__ import annotations

import pytest

import pg_shop
from truequery.adapters import dbt_profiles as D
from truequery.adapters import errors

WRITERS = ("super", "member", "create", "wad", "bypassrls", "createrole",
           "readfiles", "writefiles", "program", "createdb", "replication",
           "signal", "nested")


@pytest.fixture(scope="module")
def shop():
    s = pg_shop.Shop()
    yield s
    s.drop()


def _open(shop, who, allow=False):
    from truequery.adapters import postgres as PG
    return PG.open_connection(
        "shop_pg", {"kind": "postgres", "dsn_env": "TQ_DSN",
                    "allow_write_role": allow},
        environ={"TQ_DSN": shop.dsn(who)})


def test_read_only_role_is_accepted(shop):
    a = _open(shop, "ro")
    try:
        assert a.role.read_only and not a.allow_write_role
        res = a.execute_readonly("SELECT count(*) AS n FROM shop.orders")
        assert res.rows == ((6,),) and res.columns == ("n",)
    finally:
        a.close()


@pytest.mark.parametrize("who,words", [
    ("super", "superuser"),
    ("member", "through its membership in another role"),
    ("create", "create tables in 1 schema"),
    ("wad", "pg_write_all_data"),
    ("bypassrls", "BYPASSRLS"),
    ("createrole", "it can create and change roles (CREATEROLE)"),
    ("readfiles", "it is a member of pg_read_server_files, so it can read "
                  "files on the database server"),
    ("writefiles", "it is a member of pg_write_server_files, so it can write "
                   "files on the database server"),
    ("program", "it is a member of pg_execute_server_program, so it can run "
                "programs on the database server"),
    ("createdb", "it can create databases (CREATEDB)"),
    ("replication", "it can start replication and change replication slots "
                    "(REPLICATION)"),
    ("signal", "it is a member of pg_signal_backend, so it can cancel and end "
               "other sessions on the database server"),
    # A membership through a group role counts.
    ("nested", "it is a member of pg_read_server_files, so it can read "
               "files on the database server"),
])
def test_write_capable_roles_are_refused_with_the_fix(shop, who, words):
    from truequery.adapters import postgres as PG
    with pytest.raises(PG.RoleRefused) as info:
        _open(shop, who)
    text = str(info.value)
    assert words in text
    assert "CREATE ROLE truequery_ro LOGIN PASSWORD '…';" in text
    assert "GRANT SELECT ON ALL TABLES IN SCHEMA \"shop\" TO truequery_ro;" in text
    assert "ALTER DEFAULT PRIVILEGES" in text
    # Opened directly (no project): the fix still points at the person's
    # own config, never DATA.md.
    assert "allow_write_role: {<this project's folder>: [shop_pg]}" in text
    assert "config.yaml), not DATA.md" in text
    # No table names in the description of what the role can do.
    assert "orders" not in text and "customers" not in text


def test_member_role_count_is_exact(shop):
    a = _open(shop, "member", allow=True)
    try:
        assert a.allow_write_role
        assert a.role.problems == (
            "it can change 1 table through its membership in another role",)
    finally:
        a.close()


def test_allowed_write_role_still_cannot_write(shop):
    a = _open(shop, "super", allow=True)
    try:
        with a._con.cursor() as cur:  # past the gate, straight to the server
            with pytest.raises(Exception) as info:
                cur.execute("DELETE FROM shop.orders")
        assert errors.error_code(info.value) == "25006"  # read-only transaction
    finally:
        a.close()
    b = _open(shop, "ro")
    try:
        assert b.execute_readonly("SELECT count(*) FROM shop.orders").rows == ((6,),)
    finally:
        b.close()


@pytest.mark.parametrize("sql", [
    "WITH d AS (DELETE FROM shop.orders RETURNING *) SELECT * FROM d",
    "WITH u AS (UPDATE shop.orders SET amount = 0 RETURNING id) SELECT count(*) FROM u",
    "SELECT * FROM shop.orders; DELETE FROM shop.orders",
    "SELECT pg_sleep(1)",
    "SELECT set_config('default_transaction_read_only', 'off', false)",
    "SELECT pg_get_object_address('function', ARRAY[email], '{}') FROM "
    "shop.customers",
])
def test_gate_refuses_before_the_server(shop, sql, monkeypatch):
    a = _open(shop, "ro")
    try:
        sent = []
        real_cursor = a._con.cursor
        monkeypatch.setattr(a._con, "cursor", lambda *k, **kw: sent.append(1) or real_cursor(*k, **kw))
        with pytest.raises(errors.QueryRefused):
            a.execute_readonly(sql)
        assert sent == []
    finally:
        a.close()


def test_statement_timeout_holds(shop):
    a = _open(shop, "ro")
    try:
        sql = ("SELECT count(*) FROM generate_series(1, 50000000) g "
               "CROSS JOIN shop.orders")
        with pytest.raises(errors.QueryTimeout) as info:
            a.execute_readonly(sql, timeout_ms=200)
        assert info.value.code == "57014"
        # The connection still works after a timeout.
        assert a.execute_readonly("SELECT 1").rows == ((1,),)
    finally:
        a.close()


def test_cast_error_keeps_sqlstate_drops_the_value(shop):
    a = _open(shop, "ro")
    try:
        with pytest.raises(errors.QueryFailed) as info:
            a.execute_readonly("SELECT CAST(email AS integer) FROM shop.customers")
        assert info.value.code == "22P02"
        assert "example.com" not in str(info.value)
        assert "[22P02]" in str(info.value)
    finally:
        a.close()


def test_row_cap_and_introspection(shop):
    a = _open(shop, "ro")
    try:
        res = a.execute_readonly("SELECT * FROM shop.order_items", max_rows=3)
        assert res.truncated and res.row_count == 3
        metas = {t.relation: t for t in a.introspect_schema(schema="shop")}
        cust = metas["shop.customers"]
        assert cust.primary_key == ("id",) and cust.unique_keys == (("email",),)
        cols = {c.name: c for c in cust.columns}
        assert cols["signed_up"].time_zone == "UTC"
        assert cols["last_seen"].time_zone is None
        assert cols["last_seen"].logical_type == "timestamp"
        assert cols["credit"].logical_type == "number" and cols["credit"].nullable
        assert metas["shop.order_items"].primary_key == ("order_id", "sku")
        assert metas["shop.raw_clicks"].primary_key == ()
    finally:
        a.close()


def test_missing_dsn_variable_names_it_not_a_value():
    pytest.importorskip("psycopg")
    from truequery.adapters import postgres as PG
    with pytest.raises(errors.AdapterError, match="TQ_NOPE isn't set"):
        PG.open_connection("x", {"kind": "postgres", "dsn_env": "TQ_NOPE"},
                           environ={})


def test_driver_missing_is_one_install_line(monkeypatch):
    import builtins
    from truequery.adapters import postgres as PG
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "psycopg":
            raise ImportError("no")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)
    with pytest.raises(PG.DriverMissing) as info:
        PG.PostgresAdapter("", connection_name="x")
    assert str(info.value) == 'Postgres needs the driver. Run: pip install "truequery[postgres]"'


# -- dbt_profiles.py --------------------------------------------------------

PROFILES = """
shop:
  target: dev
  outputs:
    dev:
      type: postgres
      host: "{{ env_var('TQ_HOST') }}"
      port: "{{ env_var('TQ_PORT', '5433') }}"
      user: reader
      password: "{{ env_var('TQ_PASS') }}"
      dbname: shop
    bad:
      type: postgres
      dbname: shop
      password: "{{ var('secret_pw') }}"
    filtered:
      type: postgres
      dbname: shop
      port: "{{ env_var('TQ_PORT') | as_number }}"
"""


def _profiles(tmp_path):
    p = tmp_path / "profiles.yml"
    p.write_text(PROFILES, encoding="utf-8")
    return str(p)


def test_dbt_env_var_with_and_without_default(tmp_path):
    env = {"TQ_HOST": "db.internal", "TQ_PASS": "s3cr{{et"}
    params = D.load_profile("shop", None, path=_profiles(tmp_path), environ=env)
    assert params == {"host": "db.internal", "port": "5433", "user": "reader",
                      "password": "s3cr{{et", "dbname": "shop"}
    env["TQ_PORT"] = "6000"
    assert D.load_profile("shop", "dev", path=_profiles(tmp_path),
                          environ=env)["port"] == "6000"


def test_dbt_unset_env_var_is_named(tmp_path):
    with pytest.raises(D.ProfileError, match="TQ_HOST, which isn't set"):
        D.load_profile("shop", "dev", path=_profiles(tmp_path), environ={})


@pytest.mark.parametrize("target", ["bad", "filtered"])
def test_dbt_other_templates_are_refused(tmp_path, target):
    with pytest.raises(D.ProfileError) as info:
        D.load_profile("shop", target, path=_profiles(tmp_path),
                       environ={"TQ_PORT": "1"})
    text = str(info.value)
    assert f"shop.outputs.{target}." in text and "doesn't read" in text
    assert "secret_pw" not in text and "as_number" not in text


def test_dbt_profiles_dir_and_missing_profile(tmp_path):
    _profiles(tmp_path)
    assert D.profiles_path({"DBT_PROFILES_DIR": str(tmp_path)}) == str(
        tmp_path / "profiles.yml")
    with pytest.raises(D.ProfileError, match="no profile named other"):
        D.load_profile("other", path=_profiles(tmp_path), environ={})


def test_dbt_profile_connection_in_data_md():
    from truequery import project as P
    conns, _ = P.validate_connections(
        {"pg": {"kind": "postgres", "dbt_profile": {"profile": "shop", "target": "dev"}}})
    assert conns["pg"]["dbt_profile"] == {"profile": "shop", "target": "dev"}
    with pytest.raises(ValueError, match="keep one"):
        P.validate_connections({"pg": {"kind": "postgres", "dsn_env": "X",
                                       "dbt_profile": {"profile": "shop"}}})
