"""W2-7 review round 1: a manifest key reaches only the relation its test
is on, as the connection resolves the name; the out-of-date check stays
inside the project and sees renamed and removed files; the hook names the
manifest; `key_source` says where each key came from; the database's own
key comes before a dbt test's; links follow dbt's own resolution."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from truequery import dbtmanifest as DM, hookquery, keylookup

from test_dbt_manifest import (FIX, PLANTED, fanout, manifest_doc, planted, run,
                               write_manifest)


@pytest.fixture(autouse=True)
def _fresh():
    keylookup.clear_cache()
    DM._CACHE.clear()
    yield
    keylookup.clear_cache()
    DM._CACHE.clear()


def in_schema(root: Path, schema: str) -> None:
    """The planted manifest, with its seeds built in another schema."""
    doc = manifest_doc()
    for node in doc["nodes"].values():
        if node.get("resource_type") in ("seed", "model"):
            node["schema"] = schema
            node["relation_name"] = f'"planted"."{schema}"."{node["alias"]}"'
    write_manifest(root / "target" / "manifest.json", doc)
    made = (PLANTED / "target" / "manifest.json").stat().st_mtime
    os.utime(root / "target" / "manifest.json", (made, made))


# -- B1: a bare name takes no key from a relation in another schema ---------------

def bare_project(tmp_path) -> Path:
    """The reviewer's case: the models are in `analytics`; `main.orders`
    is another table, one row per order line (order_id repeats)."""
    import duckdb
    root = planted(tmp_path)
    in_schema(root, "analytics")
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    con.execute("CREATE SCHEMA analytics")
    con.execute("CREATE TABLE analytics.orders AS SELECT * FROM main.orders")
    con.execute("CREATE TABLE analytics.order_items AS SELECT * FROM main.order_items")
    con.execute("DROP TABLE main.orders")
    con.execute("CREATE TABLE main.orders (order_id INTEGER, customer_id INTEGER, "
                "amount INTEGER)")
    con.execute("INSERT INTO main.orders VALUES (1, 1, 50), (1, 1, 50), (2, 2, 80), "
                "(3, 1, 50)")
    con.execute("CREATE TABLE main.customers (customer_id INTEGER, region TEXT)")
    con.execute("INSERT INTO main.customers VALUES (1, 'north'), (2, 'south')")
    con.close()
    (root / "models" / "by_region.sql").write_text(
        "select c.region, sum(o.amount) as revenue\nfrom orders as o\n"
        "join customers as c on c.customer_id = o.customer_id\ngroup by c.region\n",
        encoding="utf-8")
    return root


def test_a_bare_name_that_resolves_elsewhere_takes_no_manifest_key(tmp_path):
    root = bare_project(tmp_path)
    code, out, err = run(root, "verify", "--query", "models/by_region.sql", "--json")
    assert code == 0, out
    checks = fanout(json.loads(out))
    assert "no confirmed key for orders" in {c["why"] for c in checks}
    assert "dbt manifest" not in err.replace("the dbt manifest target", "")


def test_the_name_of_the_tested_relation_takes_its_key(tmp_path):
    root = bare_project(tmp_path)
    (root / "models" / "rev.sql").write_text(
        "select o.customer_id, sum(o.amount) as revenue from analytics.orders o "
        "join analytics.order_items i on i.order_id = o.order_id "
        "group by o.customer_id\n", encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "models/rev.sql", "--json")
    assert code == 1
    [orders] = [c for c in fanout(json.loads(out))
                if c["metrics"].get("table") == "analytics.orders"]
    assert orders["status"] == "fail" and orders["metrics"]["key_source"] == "dbt"
    assert ("truequery: keys declared by the dbt manifest target/manifest.json (its "
            "unique tests; not enforced by the database): analytics.orders "
            "(order_id)") in err.splitlines()


def test_the_hook_takes_no_key_for_a_bare_name_that_resolves_elsewhere(tmp_path):
    from truequery import project as P
    root = bare_project(tmp_path)
    outcome = hookquery.run_check(
        str(root), P.load_config(str(root)), {}, connection="shop",
        sql=(root / "models" / "by_region.sql").read_text(),
        rel="models/by_region.sql", deadline=hookquery.Deadline())
    assert "result/join-fanout" not in outcome.open_slugs


def test_another_duckdb_file_takes_no_key(tmp_path):
    # The manifest's database is `planted`; the same tables in a file
    # called `copy` are another database.
    root = planted(tmp_path)
    (root / "data" / "planted.duckdb").rename(root / "data" / "copy.duckdb")
    text = (root / "DATA.md").read_text().replace("planted.duckdb", "copy.duckdb")
    (root / "DATA.md").write_text(text)
    code, out, _ = run(root, "verify", "--query", "models/customer_revenue.sql",
                       "--json")
    assert code == 0
    assert "no confirmed key for main.orders" in {c["why"] for c in fanout(json.loads(out))}


class _Postgres:
    """A stand-in for the Postgres adapter: only name resolution."""
    dialect = "postgres"

    def __init__(self, found):
        self.found = found

    def resolve_relation(self, name):
        return self.found.get(name)


def test_on_postgres_a_quoted_model_name_is_not_its_unquoted_namesake(tmp_path):
    doc = manifest_doc()
    for node in doc["nodes"].values():
        if node.get("resource_type") == "seed" and node["name"] == "orders":
            node["alias"] = "Big_Orders"
    found = DM.load(str(write_manifest(tmp_path / "m.json", doc)))
    # `big_orders` unquoted is another table on Postgres.
    keys = keylookup._manifest_result_keys(
        found, {}, "select * from big_orders", "postgres",
        _Postgres({"big_orders": "main.big_orders"}))
    assert keys == {}
    keys = keylookup._manifest_result_keys(
        found, {}, 'select * from "Big_Orders"', "postgres",
        _Postgres({'"Big_Orders"': "main.Big_Orders"}))
    assert keys == {"big_orders": [["order_id"]]}


def test_two_spellings_resolving_to_different_tables_lend_nothing(tmp_path):
    found = DM.load(str(PLANTED / "target" / "manifest.json"))
    keys = keylookup._manifest_result_keys(
        found, {}, 'select * from "orders" a join orders b on a.x = b.x', "postgres",
        _Postgres({'"orders"': "main.orders", "orders": "other.orders"}))
    assert keys == {}


def test_without_a_connection_no_manifest_key_is_lent():
    found = DM.load(str(PLANTED / "target" / "manifest.json"))
    assert keylookup._manifest_result_keys(found, {}, "select * from orders",
                                           "duckdb", None) == {}


def test_facts_table_shows_no_dbt_fact_on_a_same_named_table_in_another_schema(
        tmp_path, monkeypatch):
    import facts_shop as S
    root = S.project(tmp_path / "proj")
    (root / "data").mkdir()
    con = sqlite3.connect(root / "data" / "shop.sqlite")
    con.execute("CREATE TABLE orders (order_id INTEGER, customer_id INTEGER, "
                "status TEXT, amount INTEGER)")
    for line in (PLANTED / "seeds" / "orders.csv").read_text().splitlines()[1:]:
        con.execute("INSERT INTO orders VALUES (?, ?, ?, ?)", line.split(","))
    con.commit()
    con.close()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert run(root, "init", "--from-db", "shop", "--measure")[0] == 0
    shutil.copy(PLANTED / "dbt_project.yml", root / "dbt_project.yml")
    in_schema(root, "analytics")     # the facts hold main.orders
    code, out, err = run(root, "facts", "table", "orders")
    assert code == 0 and "dbt test" not in out, out
    in_schema(root, "main")
    keylookup.clear_cache()
    DM._CACHE.clear()
    code, out, _ = run(root, "facts", "table", "orders")
    assert "declared by a dbt test" in out


# -- B2: the out-of-date check stays inside the project ----------------------------

def outside_project(tmp_path) -> tuple[Path, Path]:
    root = planted(tmp_path)
    outside = tmp_path / "outside" / "secret_folder"
    outside.mkdir(parents=True)
    newer = outside / "customer_list_2026.csv"
    newer.write_text("x\n")
    made = (root / "target" / "manifest.json").stat().st_mtime
    os.utime(newer, (made + 600, made + 600))
    os.utime(outside, (made + 600, made + 600))
    text = (root / "dbt_project.yml").read_text().replace(
        'model-paths: ["models"]', f'model-paths: ["models", "{(tmp_path / "outside").as_posix()}"]')
    (root / "dbt_project.yml").write_text(text)
    os.utime(root / "dbt_project.yml", (made, made))
    return root, newer


def test_the_out_of_date_check_never_looks_outside_the_project(tmp_path):
    root, newer = outside_project(tmp_path)
    code, out, err = run(root, "verify", "--query", "models/customer_revenue.sql")
    assert code == 1
    assert "customer_list_2026" not in err and "secret_folder" not in err
    assert "is older than" not in err


def test_over_mcp_the_out_of_date_check_names_nothing_outside(tmp_path):
    from truequery import mcp_server
    root, _ = outside_project(tmp_path)
    code, out, err = mcp_server._run_cli_in_root(
        ["verify", "--query", "models/customer_revenue.sql"], str(root.resolve()))
    assert "customer_list_2026" not in out + err and "secret_folder" not in out + err


def test_a_linked_model_folder_out_of_the_project_isnt_walked(tmp_path):
    root, newer = outside_project(tmp_path)
    text = (root / "dbt_project.yml").read_text().replace(
        f', "{(tmp_path / "outside").as_posix()}"', ', "more"')
    (root / "dbt_project.yml").write_text(text)
    try:
        os.symlink(tmp_path / "outside", root / "more")
    except OSError:
        pytest.skip("this system can't make symbolic links")
    made = (root / "target" / "manifest.json").stat().st_mtime
    os.utime(root / "dbt_project.yml", (made, made))
    assert DM.stale(str(root / "target" / "manifest.json"), str(root),
                    lambda p: __import__("yaml").safe_load(open(p))) is None


# -- smaller 1: renamed and removed files make the manifest out of date -----------

def test_a_renamed_seed_makes_the_manifest_out_of_date(tmp_path):
    root = planted(tmp_path)
    (root / "seeds" / "orders.csv").rename(root / "seeds" / "orders_raw.csv")
    code, out, err = run(root, "dbt", "facts")
    assert code == 0
    assert ("truequery: the dbt manifest target/manifest.json is older than the "
            "folder seeds (a file in it was added, renamed or removed): its tests "
            "are used as they were at the last `dbt parse`; run `dbt parse` to "
            "bring it up to date") in err.splitlines()


def test_a_removed_model_listed_by_the_manifest_is_seen_even_with_old_times(tmp_path):
    root = planted(tmp_path)
    (root / "models" / "customer_revenue_items_first.sql").unlink()
    made = (root / "target" / "manifest.json").stat().st_mtime
    os.utime(root / "models", (made - 60, made - 60))   # as a fresh checkout
    code, out, err = run(root, "dbt", "facts")
    assert ("truequery: the dbt manifest target/manifest.json lists "
            "models/customer_revenue_items_first.sql, which is no longer in the "
            "project: its tests are used as they were at the last `dbt parse`; "
            "run `dbt parse` to bring it up to date") in err.splitlines()


def test_a_listed_file_with_dots_is_never_looked_up(tmp_path):
    root = planted(tmp_path)
    doc = manifest_doc()
    doc["nodes"]["seed.planted.orders"]["original_file_path"] = "../../etc/passwd_x"
    write_manifest(root / "target" / "manifest.json", doc)
    made = (root / "seeds").stat().st_mtime
    os.utime(root / "target" / "manifest.json", (made + 1, made + 1))
    assert run(root, "dbt", "facts")[2] == ""


# -- smaller 2 and 3: the hook names the manifest; key_source -----------------------

def test_the_hook_names_the_manifest_and_says_when_it_is_out_of_date(tmp_path):
    from truequery import project as P
    root = planted(tmp_path)
    sql = (root / "models" / "customer_revenue.sql").read_text()
    cfg = P.load_config(str(root))
    outcome = hookquery.run_check(str(root), cfg, {}, connection="shop", sql=sql,
                                  rel="models/customer_revenue.sql",
                                  deadline=hookquery.Deadline())
    assert ("[TrueQuery] keys declared by the dbt manifest target/manifest.json (its "
            "unique tests; not enforced by the database): main.orders (order_id)"
            ) in outcome.lines
    made = (root / "target" / "manifest.json").stat().st_mtime
    os.utime(root / "models" / "customer_revenue.sql", (made + 60, made + 60))
    keylookup.clear_cache()
    outcome = hookquery.run_check(str(root), cfg, {}, connection="shop", sql=sql,
                                  rel="models/customer_revenue.sql",
                                  deadline=hookquery.Deadline())
    assert ("[TrueQuery] the dbt manifest target/manifest.json is older than "
            "models/customer_revenue.sql: its tests are used as they were at the "
            "last `dbt parse`; run `dbt parse` to bring it up to date") in outcome.lines


def test_key_source_is_in_json_and_evidence_and_no_value_is(tmp_path):
    root = planted(tmp_path)
    code, out, _ = run(root, "verify", "--query", "models/customer_revenue.sql",
                       "--json")
    sources = {c["metrics"]["table"]: c["metrics"].get("key_source")
               for c in fanout(json.loads(out)) if c["metrics"].get("key")}
    assert sources == {"main.orders": "dbt", "main.order_items": "dbt"}
    evidence = (root / ".truequery" / "evidence.jsonl").read_text()
    record = json.loads(evidence.splitlines()[-1])
    assert {c["metrics"].get("key_source") for c in record["checks"]
            if c["rule"] == "result/join-fanout"} == {"dbt"}
    for value in ("placed", "completed", "returned"):
        assert value not in evidence


# -- smaller 4: the database's own key comes before a dbt test's -------------------

def test_the_databases_key_comes_before_the_manifests(tmp_path):
    import duckdb
    root = planted(tmp_path)
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    con.execute("CREATE TABLE o2 AS SELECT row_number() OVER () AS row_id, * FROM orders")
    con.execute("DROP TABLE orders")
    con.execute("CREATE TABLE orders (row_id BIGINT PRIMARY KEY, order_id BIGINT, "
                "customer_id BIGINT, status VARCHAR, amount BIGINT)")
    con.execute("INSERT INTO orders SELECT * FROM o2")
    con.execute("DROP TABLE o2")
    con.close()
    code, out, _ = run(root, "verify", "--query", "models/customer_revenue.sql",
                       "--json")
    [orders] = [c for c in fanout(json.loads(out))
                if c["metrics"].get("table") == "main.orders"]
    assert orders["metrics"]["key"] == ["row_id"]
    assert orders["metrics"]["key_source"] == "database"


# -- smaller 8: links as dbt resolved them; refs look in the root project first ----

def two_orders(doc: dict) -> dict:
    """A package `other` with its own `orders` model."""
    doc = copy.deepcopy(doc)
    seed = doc["nodes"]["seed.planted.orders"]
    other = copy.deepcopy(seed)
    other.update(unique_id="model.other.orders", resource_type="model",
                 package_name="other", schema="other_schema")
    other.setdefault("config", {})["materialized"] = "table"
    doc["nodes"]["model.other.orders"] = other
    return doc


def test_a_link_points_at_the_node_dbt_resolved(tmp_path):
    doc = two_orders(manifest_doc())
    [uid] = [u for u in doc["nodes"] if "relationships" in u]
    doc["nodes"][uid]["package_name"] = "other"   # a test written in the package
    m = DM.load(str(write_manifest(tmp_path / "m.json", doc)))
    [link] = m.mapped(DM.LINK)
    assert link.to.unique_id == "seed.planted.orders"      # its depends_on


def test_a_ref_looks_in_the_root_project_first():
    index = DM._Index(two_orders(manifest_doc()))
    assert index.ref([(None, "orders")], "other") == "seed.planted.orders"


def test_coverage_is_unchanged_on_the_fixtures():
    m = DM.load(str(FIX / "kinds" / "target" / "manifest.json"))
    assert (len(m.tests), len(m.mapped()), len(m.unused())) == (25, 14, 11)


# -- smaller 11: a key with a space is quoted in the fix -----------------------------

def test_the_fix_quotes_a_key_with_a_space(tmp_path):
    import duckdb
    root = planted(tmp_path, manifest=False)
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    con.execute('CREATE TABLE spaced ("Order ID" INTEGER PRIMARY KEY, amount INTEGER)')
    con.execute("INSERT INTO spaced SELECT order_id, amount FROM orders")
    con.close()
    (root / "models" / "spaced.sql").write_text(
        'select sum(b.amount) as revenue, count(i.item_id) as items from spaced b '
        'join order_items i on i.order_id = b."Order ID"\n', encoding="utf-8")
    code, out, _ = run(root, "verify", "--query", "models/spaced.sql", "--json")
    [spaced] = [c for c in fanout(json.loads(out)) if c["status"] == "fail"]
    assert 'b."Order ID"' in spaced["fix"], spaced["fix"]
