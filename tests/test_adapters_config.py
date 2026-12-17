"""`connections:` in DATA.md: kinds, paths, no secrets, and
`location.connection` in contracts, checked by `truequery contract validate`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from truequery import cli
from truequery import project as P

SCHEMAS = Path(P.__file__).parent / "schemas"


def _project(tmp_path: Path, config: str, contracts: dict | None = None) -> Path:
    (tmp_path / "DATA.md").write_text(f"# Data\n\n```tq-config\n{config}\n```\n",
                                      encoding="utf-8")
    if contracts:
        (tmp_path / "contracts").mkdir()
        for name, text in contracts.items():
            (tmp_path / "contracts" / name).write_text(text, encoding="utf-8")
    return tmp_path


GOOD = """connections:
  shop_local: {kind: duckdb, path: data/shop.duckdb}
  lite: {kind: sqlite, path: data/shop.sqlite, allow_write_role: false}
  prod_ro:    {kind: postgres, dsn_env: TRUEQUERY_PG_DSN}
  sales_ro:   {kind: mysql, dsn_env: TRUEQUERY_MYSQL_DSN}
default_connection: shop_local"""


def test_good_config_loads(tmp_path):
    config = P.load_config(str(_project(tmp_path, GOOD)))
    assert config["default_connection"] == "shop_local"
    assert config["connections"] == {
        "shop_local": {"kind": "duckdb", "path": "data/shop.duckdb"},
        "lite": {"kind": "sqlite", "path": "data/shop.sqlite"},
        "prod_ro": {"kind": "postgres", "dsn_env": "TRUEQUERY_PG_DSN"},
        "sales_ro": {"kind": "mysql", "dsn_env": "TRUEQUERY_MYSQL_DSN"},
    }


def test_allow_write_role_true_in_data_md_is_marked_not_honoured(tmp_path):
    """DATA.md still loads (static checks, hooks), but the connection only
    carries a marker that makes opening it a refusal; nothing in the entry
    lets a role that can write through."""
    config = P.load_config(str(_project(tmp_path, (
        "connections:\n  pg: {kind: postgres, dsn_env: X, "
        "allow_write_role: true}"))))
    assert config["connections"]["pg"] == {
        "kind": "postgres", "dsn_env": "X", "allow_write_role_in_data_md": True}


def test_no_connections_is_unchanged(tmp_path):
    config = P.load_config(str(_project(tmp_path, "dialect: duckdb")))
    assert "connections" not in config and "default_connection" not in config


SECRET = "hunter2-SECRET"


@pytest.mark.parametrize("config,words", [
    ("connections:\n  prod: {kind: postgres, dsn_env: X, password: " + SECRET + "}",
     "connections.prod.password holds a secret"),
    ("connections:\n  prod: {kind: postgres, dsn_env: X, api_token: " + SECRET + "}",
     "connections.prod.api_token holds a secret"),
    ("connections:\n  prod: {kind: postgres, dsn_env: X, Client_Secret: " + SECRET + "}",
     "connections.prod.Client_Secret holds a secret"),
    ("connections:\n  prod: {kind: postgres, dsn_env: X, private_key: " + SECRET + "}",
     "connections.prod.private_key holds a secret"),
    ("connections:\n  prod: {kind: postgres, dsn_env: X, opts: {passphrase: " + SECRET + "}}",
     "connections.prod.opts.passphrase holds a secret"),
    ("connections:\n  prod: {kind: postgres, dsn_env: 'postgres://u:" + SECRET + "@h/db'}",
     "connections.prod.dsn_env looks like a connection string with a password"),
    ("connections:\n  prod: {kind: postgres, dsn_env: X, dsn: 'postgresql://me:"
     + SECRET + "@db.example.com:5432/shop'}",
     "connections.prod.dsn looks like a connection string"),
    ("connections:\n  prod: {kind: duckdb, path: 'x', extra: ['ok', 'mysql://a:"
     + SECRET + "@h']}", "connections.prod.extra[1] looks like"),
    ("connections:\n  'postgres://u:" + SECRET + "@h': {kind: duckdb, path: x}",
     "connections has a key that looks like a connection string"),
    ("connections: {}\ndefault_connection: 'postgres://u:" + SECRET + "@h/db'",
     "default_connection looks like a connection string"),
])
def test_inline_secrets_refused_without_echo(tmp_path, config, words):
    with pytest.raises(P.ConfigError) as info:
        P.load_config(str(_project(tmp_path, config)))
    message = str(info.value)
    assert words in message
    assert SECRET not in message and "hunter2" not in message
    assert "dsn_env" in message  # says what to do instead


@pytest.mark.parametrize("config,words", [
    ("connections: [a]", "connections must be a mapping"),
    ("connections:\n  x: duckdb", "connections.x must be a mapping"),
    ("connections:\n  x: {kind: oracle, path: a}", "connections.x.kind must be one of"),
    ("connections:\n  x: {kind: mysql, path: a}", "doesn't take: path"),
    ("connections:\n  x: {kind: mysql}", "dsn_env must name the environment variable"),
    ("connections:\n  x: {kind: mysql, dsn_env: 'not a name'}", "dsn_env must name"),
    ("connections:\n  x: {kind: mysql, dsn_env: X, dbt_profile: {profile: p}}",
     "doesn't take: dbt_profile"),
    ("connections:\n  x: {kind: duckdb}", "connections.x.path must be a file path"),
    ("connections:\n  x: {kind: duckdb, path: ../out.duckdb}", "without '..'"),
    ("connections:\n  x: {kind: duckdb, path: /abs/out.duckdb}", "relative to the project"),
    ("connections:\n  x: {kind: duckdb, path: '~/out.duckdb'}", "relative to the project"),
    ("connections:\n  x: {kind: duckdb, path: 'data/*.duckdb'}", "wildcards"),
    ("connections:\n  x: {kind: duckdb, path: a, dsn_env: X}", "doesn't take: dsn_env"),
    ("connections:\n  x: {kind: postgres, path: a}", "doesn't take: path"),
    ("connections:\n  x: {kind: postgres}", "dsn_env must name the environment variable"),
    ("connections:\n  x: {kind: postgres, dsn_env: 'not a name'}", "dsn_env must name"),
    ("connections:\n  x: {kind: duckdb, path: a, allow_write_role: 'yes'}",
     "allow_write_role must be true or false"),
    ("connections:\n  'a.b': {kind: duckdb, path: a}", "must be a plain name"),
    ("connections:\n  x: {kind: duckdb, path: a}\ndefault_connection: y",
     "default_connection must be the name of a connection"),
    ("default_connection: y", "default_connection must be the name"),
])
def test_bad_connections(tmp_path, config, words):
    with pytest.raises(P.ConfigError) as info:
        P.load_config(str(_project(tmp_path, config)))
    assert words in str(info.value)


def test_schema_agrees(tmp_path):
    jsonschema = pytest.importorskip("jsonschema")
    import yaml
    schema = json.loads((SCHEMAS / "tq-config.schema.json").read_text())
    jsonschema.validate(yaml.safe_load(GOOD), schema)
    for bad in (
        {"connections": {"x": {"kind": "duckdb", "path": "../a.duckdb"}}},
        {"connections": {"x": {"kind": "duckdb", "path": "/a.duckdb"}}},
        {"connections": {"x": {"kind": "duckdb", "path": "a", "password": "p"}}},
        {"connections": {"x": {"kind": "postgres", "dsn_env": "X", "token": "t"}}},
        {"connections": {"x": {"kind": "postgres"}}},
        {"connections": {"x": {"kind": "mysql", "path": "a"}}},
        {"connections": {"x": {"kind": "mysql"}}},
        {"connections": {"x": {"kind": "mysql", "dsn_env": "X",
                               "dbt_profile": {"profile": "p"}}}},
        {"connections": {"x": {"kind": "oracle", "dsn_env": "X"}}},
        {"connections": {"x": {"kind": "duckdb", "path": "a",
                               "allow_write_role": True}}},
        {"connections": {"x": {"kind": "postgres", "dsn_env": "X",
                               "allow_write_role": True}}},
        {"connections": {"x": {"kind": "mysql", "dsn_env": "X",
                               "allow_write_role": True}}},
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, schema)


CONTRACT = """version: 2
dataset: orders
meaning: One row per order.
grain: one row per order
keys: [id]
location: {{relation: main.orders{extra}}}
columns:
  id: {{type: integer}}
"""


def test_contract_location_connection(tmp_path, capsys, monkeypatch):
    root = _project(tmp_path, GOOD, {
        "a.yaml": CONTRACT.format(extra=", connection: shop_local"),
        "b.yaml": CONTRACT.replace("orders", "users").format(extra=", connection: nope"),
    })
    monkeypatch.chdir(root)
    report = P.validate_contracts_and_metrics(str(root))
    assert report["connections"] == ["lite", "prod_ro", "sales_ro", "shop_local"]
    assert [p["message"] for p in report["problems"]] == [
        "location.connection references undeclared connection 'nope' "
        "(declare it under `connections:` in DATA.md tq-config)"]
    assert cli.main(["contract", "validate"]) == cli.EXIT_FINDINGS
    out = capsys.readouterr().out
    assert "contracts/b.yaml: [error] contract: location.connection references" in out


def test_contract_connection_with_database_refused(tmp_path):
    root = _project(tmp_path, GOOD, {
        "a.yaml": CONTRACT.format(extra=", database: data/shop.duckdb, connection: shop_local"),
    })
    report = P.validate_contracts_and_metrics(str(root))
    assert "keep one" in report["problems"][0]["message"]


def test_contract_connection_does_not_change_the_checker(tmp_path):
    """The checker still loads a contract whose connection isn't declared:
    only `contract validate` reports it."""
    root = _project(tmp_path, "dialect: duckdb", {
        "a.yaml": CONTRACT.format(extra=", connection: nope")})
    contracts, problems = P.load_contracts_reporting(str(root))
    assert "orders" in contracts and problems == []


def test_contract_schema_connection():
    jsonschema = pytest.importorskip("jsonschema")
    import yaml
    schema = json.loads((SCHEMAS / "contract-v2.schema.json").read_text())
    jsonschema.validate(yaml.safe_load(CONTRACT.format(extra=", connection: shop_local")),
                        schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(yaml.safe_load(CONTRACT.format(
            extra=", database: a.duckdb, connection: shop_local")), schema)


def test_cli_secret_not_echoed(tmp_path, capsys, monkeypatch):
    for config in ("connections:\n  prod_ro:\n    kind: postgres\n    dsn_env: X\n"
                   f"    password: {SECRET}",
                   f"connections:\n  prod_ro: {{kind: postgres, dsn_env: 'postgres://u:{SECRET}@h/db'}}"):
        root = tmp_path / str(abs(hash(config)))
        root.mkdir()
        _project(root, config)
        monkeypatch.chdir(root)
        assert cli.main(["contract", "validate"]) == cli.EXIT_ERROR
        captured = capsys.readouterr()
        assert SECRET not in captured.out + captured.err
        assert "connections.prod_ro" in captured.err
