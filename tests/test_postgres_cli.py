"""`truequery init --from-db`, `verify` and `verify --schema` on a real
Postgres (TRUEQUERY_TEST_PG_DSN), through the CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import pg_shop
import userconfig
from truequery import cli

ENV = "TQ_SHOP_DSN"


@pytest.fixture(scope="module")
def shop():
    s = pg_shop.Shop()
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


@pytest.fixture
def project(tmp_path, shop, monkeypatch):
    monkeypatch.setenv(ENV, shop.dsn("ro"))
    return pg_shop.write_project(tmp_path / "proj", env=ENV)


RAW_CLICKS = """version: 2
dataset: raw_clicks
kind: table
location: {connection: shop_pg, relation: shop.raw_clicks}
grain: one row per click
keys: [[user_id, page, ts]]
columns:
  user_id: {type: integer}
  page: {type: string}
  ts: {type: string}
"""


def test_init_from_db_on_the_shop(capsys, project):
    code, out, err = tq(capsys, project, "init", "--from-db", "shop_pg",
                        "--schema", "shop")
    assert code == 0, err
    for name in ("customers", "orders", "order_items", "users", "raw_clicks"):
        assert f"wrote contracts/{name}.yaml (draft)" in out
    assert "no table was scanned" in out
    text = (project / "contracts" / "customers.yaml").read_text()
    import yaml
    doc = yaml.safe_load(text)
    assert doc["location"] == {"connection": "shop_pg", "relation": "shop.customers"}
    assert doc["keys"] == ["id", "email"] and doc["kind"] == "table"
    assert "time_zone: UTC" in text and "time_zone: naive" in text
    assert "pii: true" in text
    assert "customers.last_seen: the column is timestamp without time zone" in out
    assert "customers.email: looks like personal data" in out
    assert yaml.safe_load((project / "contracts" / "order_items.yaml").read_text())[
        "keys"] == [["order_id", "sku"]]
    code, out, err = tq(capsys, project, "contract", "validate")
    assert code == 0, out + err
    # Never overwrites: a second run keeps every contract.
    before = (project / "contracts" / "orders.yaml").read_text()
    (project / "contracts" / "orders.yaml").write_text(before + "# mine\n")
    code, out, _ = tq(capsys, project, "init", "--from-db", "shop_pg")
    assert code == 0 and "0 draft contracts written" in out
    assert (project / "contracts" / "orders.yaml").read_text().endswith("# mine\n")


def test_verify_passes_then_fails_on_a_duplicate_key(capsys, project):
    tq(capsys, project, "init", "--from-db", "shop_pg", "--tables", "orders,users")
    code, out, err = tq(capsys, project, "verify")
    assert code in (0, 3), out + err
    assert "Verified" in out and "connection shop_pg, table shop.orders" in out
    assert "Found" not in out
    (project / "contracts" / "raw_clicks.yaml").write_text(RAW_CLICKS)
    code, out, err = tq(capsys, project, "verify", "raw_clicks")
    assert code == 1, out + err
    assert "Found" in out and "raw_clicks" in out
    ev = (project / ".truequery" / "evidence.jsonl").read_text()
    assert '"status": "failed"' in ev


def test_verify_schema_added_dropped_retyped(capsys, project, shop):
    tq(capsys, project, "init", "--from-db", "shop_pg", "--tables", "customers")
    code, out, _ = tq(capsys, project, "verify", "--schema")
    assert code == 0 and "Matches" in out
    shop.run_admin([
        "ALTER TABLE shop.customers ADD COLUMN note text",
        "ALTER TABLE shop.customers DROP COLUMN credit",
        "ALTER TABLE shop.customers ALTER COLUMN signed_up TYPE text",
        "ALTER TABLE shop.customers DROP CONSTRAINT customers_email_key",
        "GRANT SELECT ON shop.customers TO " + shop.role["ro"],
    ])
    try:
        code, out, _ = tq(capsys, project, "verify", "--schema",
                          "--connection", "shop_pg")
        assert code == 1
        assert "column note is in the table but not in the contract" in out
        assert "column credit is in the contract but not in the table" in out
        assert "column signed_up: the contract says timestamp, the table has text" in out
        assert "key (email) is declared in the contract, but the database doesn't enforce it" in out
        code, out, _ = tq(capsys, project, "verify", "--schema", "--json")
        doc = json.loads(out)
        assert doc["exit_code"] == 1 and len(doc["tables"][0]["differences"]) == 4
    finally:
        shop.run_admin([
            "ALTER TABLE shop.customers DROP COLUMN note",
            "ALTER TABLE shop.customers ADD COLUMN credit numeric(10,2)",
            "ALTER TABLE shop.customers ALTER COLUMN signed_up TYPE timestamptz "
            "USING signed_up::timestamptz",
            "ALTER TABLE shop.customers ADD CONSTRAINT customers_email_key UNIQUE (email)",
        ])


@pytest.mark.parametrize("who", ["super", "member", "wad"])
def test_cli_refuses_a_write_role_exit_2(capsys, project, shop, monkeypatch, who):
    monkeypatch.setenv(ENV, shop.dsn(who))
    for argv in (["init", "--from-db", "shop_pg"], ["verify", "--schema"]):
        if argv[0] == "verify":
            (project / "contracts").mkdir(exist_ok=True)
            (project / "contracts" / "raw_clicks.yaml").write_text(RAW_CLICKS)
        code, out, err = tq(capsys, project, *argv)
        assert code == 2, (argv, out, err)
        assert "the role can write, so TrueQuery won't use it" in err
        assert "GRANT SELECT ON ALL TABLES IN SCHEMA" in err
        # The fix names the person's own config, with this project's folder.
        from truequery import settings
        assert settings.write_role_snippet(str(project), "shop_pg") in err
        assert "config.yaml), not DATA.md" in err
    code, out, err = tq(capsys, project, "verify")
    assert code == 2 and "CREATE ROLE truequery_ro" in err


def test_allow_write_role_warns_in_every_run(capsys, tmp_path, shop, monkeypatch):
    monkeypatch.setenv(ENV, shop.dsn("member"))
    root = pg_shop.write_project(tmp_path / "p", env=ENV)
    userconfig.allow_write_role_for(root)
    note = "connected as a role that can write; reads only, in a read-only transaction"
    code, out, err = tq(capsys, root, "init", "--from-db", "shop_pg",
                        "--tables", "orders")
    assert code == 0 and note in out and note in err
    for argv in (["verify"], ["verify", "--schema"], ["verify", "--json"]):
        code, out, err = tq(capsys, root, *argv)
        assert note in out, argv
    code, out, err = tq(capsys, root, "review", "--data", ".")
    assert note in out


def test_pii_value_in_a_cast_error_appears_nowhere(capsys, project, shop):
    shop.run_admin([
        "CREATE VIEW shop.customer_numbers AS SELECT id, email::int AS email_num "
        "FROM shop.customers",
        "GRANT SELECT ON shop.customer_numbers TO " + shop.role["ro"],
    ])
    try:
        (project / "contracts").mkdir(exist_ok=True)
        (project / "contracts" / "customer_numbers.yaml").write_text(
            "version: 2\ndataset: customer_numbers\nkind: table\n"
            "location: {connection: shop_pg, relation: shop.customer_numbers}\n"
            "grain: one row per id\nkeys: [id]\ncolumns:\n"
            "  id: {type: integer, nullable: false}\n"
            "  email_num: {type: integer, nullable: false, pii: true}\n")
        seen = []
        for argv in (["verify", "--verbose"], ["verify", "--json"],
                     ["review", "--data", "."]):
            code, out, err = tq(capsys, project, *argv)
            seen.append(out + err)
        seen.append((project / ".truequery" / "evidence.jsonl").read_text())
        joined = "\n".join(seen)
        assert "22P02" in joined  # the error is reported…
        for value in ("ann@example.com", "bob@example.com", "example.com"):
            assert value not in joined  # …without the value
    finally:
        shop.run_admin(["DROP VIEW shop.customer_numbers"])


def test_mcp_verify_reads_connection_tables(capsys, project):
    """The join PR lifted A1b's switch: `truequery_verify` reads the tables
    on a connection, with the DSN from the server's environment."""
    from truequery import mcp_server
    tq(capsys, project, "init", "--from-db", "shop_pg", "--tables", "orders")
    code, out, _ = mcp_server._run_cli_in_root(["verify"], str(project.resolve()))
    assert "which the MCP tools don't read yet" not in out
    assert "connection shop_pg" in out
    cli_code, cli_out, _ = tq(capsys, project, "verify")
    assert code == cli_code and "Verified" in cli_out


def test_mcp_refuses_dbt_profile_connections(capsys, tmp_path, monkeypatch):
    """Under MCP a connection string comes only from the server's env."""
    from truequery import mcp_server
    from truequery.adapters import postgres as PG
    root = tmp_path / "dbtproj"
    root.mkdir()
    (root / "DATA.md").write_text(
        "# DATA.md\n```tq-config\nconnections:\n  wh: {kind: postgres, "
        "dbt_profile: {profile: shop}}\ndefault_connection: wh\n```\n",
        encoding="utf-8")
    code, out, err = mcp_server._run_cli_in_root(
        ["verify", "--sql", "SELECT 1 AS x"], str(root.resolve()))
    assert code == 3
    assert "only from an environment variable in the MCP server's environment" in err
    assert PG.DSN_ENV_ONLY is False


def test_data_md_allow_write_role_is_refused_before_connecting(
        capsys, tmp_path, shop, monkeypatch):
    """`allow_write_role: true` in DATA.md no longer lets a role that can
    write through, and an entry in the user config for another connection
    name doesn't either."""
    monkeypatch.setenv(ENV, shop.dsn("member"))
    root = pg_shop.write_project(tmp_path / "p", env=ENV,
                                 extra=", allow_write_role: true")
    code, out, err = tq(capsys, root, "init", "--from-db", "shop_pg")
    assert code == 2 and out == ""
    assert ("allow_write_role in DATA.md is no longer read, because DATA.md "
            "is shared with the project") in err
    root2 = pg_shop.write_project(tmp_path / "p2", env=ENV)
    userconfig.allow_write_role_for(root2, "other_pg")
    userconfig.allow_write_role_for(root, "shop_pg")  # another project's folder
    code, out, err = tq(capsys, root2, "init", "--from-db", "shop_pg")
    assert code == 2 and "the role can write, so TrueQuery won't use it" in err
