"""The dbt manifest reader (dbtmanifest.py): every test node maps to one
declared fact or one reason it isn't used; manifest keys reach the result
checks (verify --query and the hook) after contracts, the checker's key
index, the facts tool and MCP (inside the root only).

The manifests under tests/fixtures/dbt_manifest/ were made by a real
`dbt parse` (make_manifests.py says how); no test here needs dbt."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from truequery import cli, dbtmanifest as DM, hookquery, keylookup

FIX = Path(__file__).parent / "fixtures" / "dbt_manifest"
KINDS = FIX / "kinds" / "target" / "manifest.json"
PLANTED = FIX / "planted"


@pytest.fixture(autouse=True)
def _fresh():
    keylookup.clear_cache()
    DM._CACHE.clear()
    yield
    keylookup.clear_cache()
    DM._CACHE.clear()


def run(root: Path, *argv) -> tuple[int, str, str]:
    out, err, old = io.StringIO(), io.StringIO(), os.getcwd()
    os.chdir(root)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
    finally:
        os.chdir(old)
    return code, out.getvalue(), err.getvalue()


def manifest_doc(path: Path = PLANTED / "target" / "manifest.json") -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_manifest(path: Path, doc: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


# -- mapping: the kinds fixture holds every fact and every reason ----------------

EXPECTED = {
    "accepted_values_customers_status__active__closed": DM.ALLOWED,
    "accepted_values_customers_tier__False__1__2__3": DM.NOT_PLAIN,
    "accepted_values_orders_status__placed__completed__returned": DM.ALLOWED,
    "assert_amount_positive": DM.SINGULAR,
    "dbt_utils_unique_combination_of_columns_fx_rates_currency__rate_date": DM.KEY,
    "dbt_utils_unique_combination_of_columns_fx_rates_lower_currency___rate_date":
        DM.EXPRESSION,
    "is_positive_orders_amount": DM.NO_FACT,
    "not_null_customers_customer_id": DM.NOT_NULL,
    "not_null_orders_amount": DM.THRESHOLD,
    "not_null_orders_customer_id": DM.WARN_ONLY,
    "not_null_orders_order_id": DM.NOT_NULL,
    "not_null_orders_snapshot_order_id": DM.NOT_NULL,
    "not_null_orders_status": DM.DISABLED,
    "relationships_orders_customer_id__customer_id__ref_customers_": DM.LINK,
    "relationships_payments_order_id__order_id__ref_old_orders_": DM.NO_TARGET,
    "source_not_null_raw_orders_order_id": DM.NOT_NULL,
    "source_relationships_raw_payments_order_id__order_id__source_raw_orders_": DM.LINK,
    "source_unique_raw_orders_order_id": DM.KEY,
    "source_unique_raw_payments_payment_id": DM.KEY,
    "unique_customers_customer_id": DM.KEY,
    "unique_customers_email": DM.WHERE,
    "unique_old_orders_order_id": DM.NO_NODE,
    "unique_orders_order_id": DM.KEY,
    "unique_orders_order_id_customer_id": DM.EXPRESSION,
    "unique_payments_payment_id": DM.KEY,
}


def test_every_test_node_maps_to_one_fact_or_one_reason():
    m = DM.load(str(KINDS))
    got = {t.unique_id.split(".")[2]: t.fact or t.reason for t in m.tests}
    assert got == EXPECTED
    assert set(DM.REASONS) <= set(got.values())          # every reason is exercised
    c = m.counts()
    assert c["mapped"] + c["unused"] == c["tests"] == len(EXPECTED)
    assert m.unit_tests == ["unit_test.kinds.orders.orders_keep_rows"]


def test_relations_are_as_dbt_resolves_them():
    m = DM.load(str(KINDS))
    by = {t.unique_id.split(".")[2]: t for t in m.tests}
    link = by["source_relationships_raw_payments_order_id__order_id__source_raw_orders_"]
    # a source's identifier, not its name; a model's alias and custom schema
    assert (link.relation.qualified, link.to.qualified, link.to_columns) == (
        "kinds.raw_data.payments", "kinds.raw_data.orders_v2", ("order_id",))
    assert by["unique_payments_payment_id"].relation.qualified == \
        "kinds.main_finance.payment_lines"
    assert by["not_null_orders_snapshot_order_id"].relation.qualified == \
        "kinds.snapshots.orders_snapshot"
    assert by["dbt_utils_unique_combination_of_columns_fx_rates_currency__rate_date"
              ].columns == ("currency", "rate_date")
    assert by["accepted_values_orders_status__placed__completed__returned"].values == (
        "placed", "completed", "returned")
    assert "error_if" in by["not_null_orders_amount"].detail


def test_keys_index_has_every_name_a_query_uses_and_no_shared_bare_name():
    keys = DM.load(str(KINDS)).keys()
    assert keys["main.orders"] == keys["orders"] == [["order_id"]]
    assert keys["kinds.raw_data.orders_v2"] == [["order_id"]]
    assert keys["fx_rates"] == [["currency", "rate_date"]]
    assert keys["payment_lines"] == [["payment_id"]]
    # the where-filtered email test and the expression key give no key
    assert keys["customers"] == [["customer_id"]]


def test_a_bare_name_two_relations_share_lends_neither_its_key(tmp_path):
    doc = manifest_doc()
    seed = doc["nodes"]["seed.planted.orders"]
    twin = copy.deepcopy(seed)
    twin.update(unique_id="seed.planted.orders_raw", name="orders_raw",
                schema="raw", alias="orders")
    doc["nodes"]["seed.planted.orders_raw"] = twin
    keys = DM.load(str(write_manifest(tmp_path / "m.json", doc))).keys()
    assert "orders" not in keys and keys["main.orders"] == [["order_id"]]


def test_a_test_turned_off_in_its_config_is_never_a_fact(tmp_path):
    doc = manifest_doc()
    uid = next(k for k in doc["nodes"] if k.startswith("test.planted.unique_orders_"))
    doc["nodes"][uid]["config"]["enabled"] = False
    m = DM.load(str(write_manifest(tmp_path / "m.json", doc)))
    t = next(t for t in m.tests if t.unique_id == uid)
    assert (t.fact, t.reason) == (None, DM.DISABLED)
    assert "orders" not in m.keys()


def test_refs_with_a_package_or_version_and_unknown_refs():
    index = DM._Index(manifest_doc())
    assert index.call("ref('orders')", "planted") == "seed.planted.orders"
    assert index.call('ref("planted", "orders")', "x") == "seed.planted.orders"
    assert index.call("{{ get_where_subquery(ref('orders')) }}", "planted") == \
        "seed.planted.orders"
    assert index.call("ref('nope')", "planted") is None
    assert index.call("ref(var('x'))", "planted") is None
    assert index.call("source('raw', 'x')", "planted") is None
    assert index.call(None, "planted") is None


# -- versions and broken files ---------------------------------------------------

@pytest.mark.parametrize("version", ["v10", "v11"])
def test_older_manifests_from_real_dbt_read_the_same(version):
    old = DM.load(str(FIX / "old" / f"{version}.json"))
    new = DM.load(str(PLANTED / "target" / "manifest.json"))
    assert old.version == int(version[1:]) and not old.warnings
    assert old.keys() == new.keys()
    assert sorted((t.fact, t.relation.name, t.columns) for t in old.tests) == \
        sorted((t.fact, t.relation.name, t.columns) for t in new.tests)


def test_v9_is_refused_and_a_newer_version_is_read_with_a_warning(tmp_path):
    with pytest.raises(DM.ManifestError, match="v9, older than v10"):
        DM.load(str(FIX / "old" / "v9.json"))
    doc = manifest_doc()
    doc["metadata"]["dbt_schema_version"] = \
        "https://schemas.getdbt.com/dbt/manifest/v13.json"
    m = DM.load(str(write_manifest(tmp_path / "m.json", doc)), shown="m.json")
    assert m.warnings == [
        "m.json is manifest v13 (dbt 1.12.8); TrueQuery was tested with v10 to "
        "v12, so it reads it as those, and a test it can't read is listed as unused"]
    assert m.keys()["orders"] == [["order_id"]]


@pytest.mark.parametrize("text, words", [
    ("{", "can't be read as JSON"),
    ("[]", "isn't a dbt manifest"),
    ('{"metadata": {"dbt_schema_version": "x"}, "nodes": {}}', "isn't a dbt manifest"),
    ("", "can't be read as JSON"),
])
def test_unreadable_files_are_refused_without_their_content(tmp_path, text, words):
    path = tmp_path / "manifest.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DM.ManifestError, match=words) as exc:
        DM.load(str(path), shown="manifest.json")
    assert str(tmp_path) not in str(exc.value)


def test_odd_nodes_are_skipped_not_a_crash(tmp_path):
    doc = manifest_doc()
    doc["nodes"]["test.planted.odd"] = {"resource_type": "test", "test_metadata": "x",
                                        "config": None}
    doc["nodes"]["junk"] = 3
    doc["disabled"] = {"test.planted.gone": [], "x": "y"}
    m = DM.load(str(write_manifest(tmp_path / "m.json", doc)))
    odd = next(t for t in m.tests if t.unique_id == "test.planted.odd")
    assert odd.reason == DM.SINGULAR


# -- truequery dbt facts ---------------------------------------------------------

def kinds_project(tmp_path) -> Path:
    root = tmp_path / "kinds"
    shutil.copytree(FIX / "kinds", root)
    return root


def test_dbt_facts_lists_every_test(tmp_path):
    root = kinds_project(tmp_path)
    code, out, err = run(root, "dbt", "facts")
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0] == ("truequery dbt facts: target/manifest.json (manifest v12, dbt "
                        "1.12.8, project kinds)")
    assert lines[1].startswith("25 tests: 14 mapped to a declared fact, 11 unused. "
                               "Unit tests: 1 ")
    assert "- kinds.main.fx_rates: currency, rate_date  (dbt_utils_unique_combination_"\
           "of_columns_fx_rates_currency__rate_date)" in lines
    assert "- kinds.raw_data.payments.order_id -> kinds.raw_data.orders_v2.order_id  " \
           "(source_relationships_raw_payments_order_id__order_id__source_raw_orders_)" \
           in lines
    assert "- kinds.main.customers.status: 'active', 'closed'  " \
           "(accepted_values_customers_status__active__closed)" in lines
    assert "- is_positive_orders_amount on kinds.main.orders: no fact for this test " \
           "(is_positive)" in lines
    assert "- not_null_orders_amount on kinds.main.orders: threshold changed " \
           "(error_if)" in lines
    assert sum(line.startswith("- ") for line in lines) == 25
    assert "tq " not in out and "TrueQuery hasn't checked" in out


def test_dbt_facts_json_accounts_for_every_test_once(tmp_path):
    root = kinds_project(tmp_path)
    code, out, err = run(root, "dbt", "facts", "--json")
    assert (code, err) == (0, "")
    doc = json.loads(out)
    ids = [t["unique_id"] for t in doc["tests"]]
    assert len(ids) == len(set(ids)) == doc["counts"]["tests"] == 25
    assert doc["counts"]["mapped"] + doc["counts"]["unused"] == 25
    assert doc["unit_tests"] == [{"unique_id": "unit_test.kinds.orders.orders_keep_rows",
                                  "status": "unused", "reason": "unit test"}]
    assert {t["status"] for t in doc["tests"]} == {"mapped", "unused"}


def test_dbt_facts_takes_a_file_or_a_project_folder(tmp_path):
    root = kinds_project(tmp_path)
    for arg in ("target/manifest.json", ".", str(root)):
        code, out, _ = run(root, "dbt", "facts", arg)
        assert code == 0 and "25 tests" in out
    code, out, _ = run(tmp_path, "dbt", "facts", "kinds")
    assert code == 0 and out.startswith("truequery dbt facts: kinds/target/manifest.json")


def test_dbt_facts_says_what_to_do_without_a_manifest(tmp_path):
    root = kinds_project(tmp_path)
    (root / "target" / "manifest.json").unlink()
    code, out, err = run(root, "dbt", "facts")
    assert (code, out) == (2, "")
    assert err == ("truequery: target/manifest.json: no such file (run `dbt parse` "
                   "to write it)\n")
    code, _, err = run(tmp_path, "dbt", "facts")
    assert code == 2 and "no dbt_project.yml here" in err
    code, _, err = run(tmp_path, "dbt", "facts", str(tmp_path))
    assert code == 2 and "has no dbt_project.yml" in err


def test_a_target_path_from_dbt_project_yml(tmp_path):
    root = kinds_project(tmp_path)
    (root / "target").rename(root / "build")
    text = (root / "dbt_project.yml").read_text() + 'target-path: "build"\n'
    (root / "dbt_project.yml").write_text(text)
    code, out, _ = run(root, "dbt", "facts")
    assert code == 0 and out.startswith("truequery dbt facts: build/manifest.json")


def test_a_stale_manifest_is_used_with_a_warning(tmp_path):
    root = kinds_project(tmp_path)
    made = (root / "target" / "manifest.json").stat().st_mtime
    os.utime(root / "models" / "orders.sql", (made + 60, made + 60))
    code, out, err = run(root, "dbt", "facts")
    assert code == 0 and "25 tests" in out
    assert err == ("truequery: the dbt manifest target/manifest.json is older than "
                   "models/orders.sql: its tests are used as they were at the last "
                   "`dbt parse`; run `dbt parse` to bring it up to date\n")


def test_a_copy_made_moments_apart_isnt_stale(tmp_path):
    root = kinds_project(tmp_path)
    made = (root / "target" / "manifest.json").stat().st_mtime
    os.utime(root / "models" / "orders.sql", (made + 1, made + 1))
    assert run(root, "dbt", "facts")[2] == ""


# -- the planted model: result/join-fanout on dbt keys alone ---------------------

def planted(tmp_path, manifest=True) -> Path:
    duckdb = pytest.importorskip("duckdb")
    root = tmp_path / "planted"
    shutil.copytree(PLANTED, root)
    if not manifest:
        shutil.rmtree(root / "target")
    (root / "data").mkdir()
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    for table in ("orders", "order_items"):
        # read_csv makes plain tables: no PRIMARY KEY, no UNIQUE
        con.execute(f"CREATE TABLE {table} AS SELECT * FROM "
                    f"read_csv('{(root / 'seeds' / (table + '.csv')).as_posix()}')")
    con.close()
    assert not (root / "contracts").exists() and not (root / "metrics").exists()
    assert [p.name for p in root.rglob("*.yml")] == ["dbt_project.yml"]
    return root


@contextlib.contextmanager
def shop(root: Path):
    """The planted project's own DuckDB connection, as the checks open it."""
    from truequery import adapters, project as P
    cfg = P.load_config(str(root))
    adapter = adapters.connect(str(root), "shop", cfg["connections"])
    try:
        yield adapter
    finally:
        adapter.close()


def fanout(doc) -> list[dict]:
    return [c for c in doc["result_checks"] if c["rule"] == "result/join-fanout"]


def test_the_planted_model_is_flagged_on_the_manifest_key(tmp_path):
    root = planted(tmp_path)
    code, out, err = run(root, "verify", "--query", "models/customer_revenue.sql",
                         "--json")
    assert code == 1
    doc = json.loads(out)
    [orders] = [c for c in fanout(doc) if c["metrics"].get("table") == "main.orders"]
    assert orders["status"] == "fail"
    assert orders["metrics"]["key"] == ["order_id"]
    assert orders["metrics"]["joined_rows"] == 10 and orders["metrics"]["distinct_keys"] == 6
    assert ("truequery: keys declared by the dbt manifest target/manifest.json (its "
            "unique tests; not enforced by the database): main.orders (order_id), "
            "main.order_items (item_id)") in err.splitlines()


def test_the_planted_model_without_the_manifest_has_no_confirmed_key(tmp_path):
    root = planted(tmp_path, manifest=False)
    code, out, err = run(root, "verify", "--query", "models/customer_revenue.sql",
                         "--json")
    assert code == 0 and "dbt manifest" not in err
    checks = fanout(json.loads(out))
    assert {c["status"] for c in checks} == {"not_applicable"}
    assert "no confirmed key for main.orders" in {c["why"] for c in checks}


def test_the_control_is_not_flagged(tmp_path):
    root = planted(tmp_path)
    code, out, _ = run(root, "verify", "--query",
                       "models/customer_revenue_items_first.sql", "--json")
    assert code == 0
    assert [c for c in fanout(json.loads(out)) if c["status"] == "fail"] == []


def test_the_text_output_names_the_finding_and_keeps_values_out_of_evidence(tmp_path):
    root = planted(tmp_path)
    code, out, err = run(root, "verify", "--query", "models/customer_revenue.sql")
    assert code == 1
    assert "[result/join-fanout] main.orders rows repeat after the join" in out
    evidence = (root / ".truequery" / "evidence.jsonl").read_text()
    for value in ("placed", "completed", "returned"):   # accepted_values
        assert value not in evidence


def test_an_explicit_manifest_and_a_missing_one(tmp_path):
    root = planted(tmp_path, manifest=False)
    shutil.copy(PLANTED / "target" / "manifest.json", root / "elsewhere.json")
    code, out, _ = run(root, "verify", "--query", "models/customer_revenue.sql",
                       "--json", "--dbt-manifest", "elsewhere.json")
    assert code == 1 and fanout(json.loads(out))[0]["status"] == "fail"
    code, out, err = run(root, "verify", "--query", "models/customer_revenue.sql",
                         "--dbt-manifest", "nope.json")
    assert (code, out) == (2, "")
    assert err == "truequery: nope.json: no such file\n"


def test_a_broken_manifest_found_by_itself_is_named_and_skipped(tmp_path):
    root = planted(tmp_path)
    (root / "target" / "manifest.json").write_text("{", encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "models/customer_revenue.sql",
                         "--json")
    assert code == 0
    assert ("truequery: the dbt manifest isn't used: target/manifest.json can't be "
            "read as JSON (JSONDecodeError)") in err.splitlines()
    assert {c["status"] for c in fanout(json.loads(out))} == {"not_applicable"}


def test_a_contract_comes_before_the_manifest(tmp_path):
    root = planted(tmp_path)
    (root / "contracts").mkdir()
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\ngrain: one row per order and status\n"
        "location: {relation: main.orders}\n"
        "keys: [[order_id, status]]\ncolumns:\n  order_id: {type: integer}\n"
        "  status: {type: string}\n", encoding="utf-8")
    contracts = {"orders": {"version": 2, "keys": [["order_id", "status"]],
                            "dataset": "orders"}}
    sql = (root / "models" / "customer_revenue.sql").read_text()
    with shop(root) as adapter:
        keys = keylookup.result_keys(str(root), "models/customer_revenue.sql",
                                     contracts, sql=sql, dialect="duckdb",
                                     adapter=adapter)
    assert keys["orders"] == [["order_id", "status"]]
    [(source, manifest)] = keys.later
    assert source == "dbt" and manifest == {"main.order_items": [["item_id"]]}
    code, out, err = run(root, "verify", "--query", "models/customer_revenue.sql",
                         "--json")
    assert err.splitlines()[-1].endswith(": main.order_items (item_id)")


def test_the_hook_takes_the_manifest_key_too(tmp_path):
    from truequery import project as P
    root = planted(tmp_path)
    sql = (root / "models" / "customer_revenue.sql").read_text()
    cfg = P.load_config(str(root))
    outcome = hookquery.run_check(str(root), cfg, {}, connection="shop", sql=sql,
                                  rel="models/customer_revenue.sql",
                                  deadline=hookquery.Deadline())
    assert outcome.status == "finding" and "result/join-fanout" in outcome.open_slugs
    shutil.rmtree(root / "target")
    keylookup.clear_cache()
    outcome = hookquery.run_check(str(root), cfg, {}, connection="shop", sql=sql,
                                  rel="models/customer_revenue.sql",
                                  deadline=hookquery.Deadline())
    assert "result/join-fanout" not in outcome.open_slugs


def test_the_checkers_key_index_reads_the_manifest(tmp_path):
    root = planted(tmp_path)
    keys = keylookup.declared_keys_for(str(root / "models" / "customer_revenue.sql"))
    assert keys["main.orders"] == [frozenset({"order_id"})]
    assert keys["orders"] == [frozenset({"order_id"})]


def test_the_checkers_key_index_skips_a_manifest_over_its_size(tmp_path, monkeypatch):
    root = planted(tmp_path)
    monkeypatch.setattr(keylookup, "STATIC_MAX_BYTES", 100)
    keys = keylookup.declared_keys_for(str(root / "models" / "customer_revenue.sql"))
    assert "orders" not in keys
    with shop(root) as adapter:
        keys = keylookup.result_keys(
            str(root), "models/customer_revenue.sql", {},
            sql="select * from orders", dialect="duckdb", adapter=adapter)
    assert keys.later == [("dbt", {"orders": [["order_id"]]})]


# -- MCP: the manifest is read inside the root only -----------------------------

def test_mcp_refuses_a_manifest_linked_out_of_the_root(tmp_path):
    from truequery import mcp_server
    root = planted(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.move(str(root / "target" / "manifest.json"), outside / "manifest.json")
    try:
        os.symlink(outside / "manifest.json", root / "target" / "manifest.json")
    except OSError:
        pytest.skip("this system can't make symbolic links")
    argv = ["verify", "--query", "models/customer_revenue.sql", "--json"]
    code, out, err = mcp_server._run_cli_in_root(argv, str(root.resolve()))
    assert code == 0
    doc, end = json.JSONDecoder().raw_decode(out[out.index("{"):])
    checks = fanout(doc)
    assert {c["status"] for c in checks} == {"not_applicable"}
    assert "no confirmed key for main.orders" in {c["why"] for c in checks}
    assert out[out.index("{") + end:].strip() == (
        "Not checked  1 file outside the project root: target/manifest.json")
    # The same files on the command line: the link is the user's own.
    code, out, _ = run(root, *argv)
    assert code == 1


def test_mcp_reads_a_manifest_inside_the_root(tmp_path):
    from truequery import mcp_server
    root = planted(tmp_path)
    argv = ["verify", "--query", "models/customer_revenue.sql", "--json"]
    code, out, _ = mcp_server._run_cli_in_root(argv, str(root.resolve()))
    assert code == 1
    doc, _ = json.JSONDecoder().raw_decode(out[out.index("{"):])
    assert fanout(doc)[0]["status"] == "fail"


# -- the facts tool shows the manifest's facts as declared by dbt tests ----------

def test_facts_table_shows_what_the_dbt_tests_declare(tmp_path, monkeypatch):
    import sqlite3

    import facts_shop as S
    root = S.project(tmp_path / "proj")
    (root / "data").mkdir()
    con = sqlite3.connect(root / "data" / "shop.sqlite")
    con.execute("CREATE TABLE orders (order_id INTEGER, customer_id INTEGER, "
                "status TEXT, amount INTEGER)")
    con.execute("CREATE TABLE order_items (item_id INTEGER, order_id INTEGER, "
                "product TEXT, quantity INTEGER)")
    for line in (PLANTED / "seeds" / "orders.csv").read_text().splitlines()[1:]:
        con.execute("INSERT INTO orders VALUES (?, ?, ?, ?)", line.split(","))
    for line in (PLANTED / "seeds" / "order_items.csv").read_text().splitlines()[1:]:
        con.execute("INSERT INTO order_items VALUES (?, ?, ?, ?)", line.split(","))
    con.commit()
    con.close()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    code, _, err = run(root, "init", "--from-db", "shop", "--measure")
    assert code == 0, err
    code, before, _ = run(root, "facts", "table", "order_items")
    assert code == 0 and "dbt" not in before
    shutil.copy(PLANTED / "dbt_project.yml", root / "dbt_project.yml")
    shutil.copytree(PLANTED / "target", root / "target")
    code, out, err = run(root, "facts", "table", "order_items")
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0].endswith('Lines saying "dbt test" are what the tests in '
                             "target/manifest.json declare.")
    assert ("order_id -> orders.order_id: declared by a dbt relationships "
            "test, not by the database") in lines
    assert any(line.strip().startswith("item_id ") and
               line.endswith("; not null by a dbt test") for line in lines)
    code, out, _ = run(root, "facts", "table", "orders")
    assert any(line.strip().startswith("status ") and line.endswith(
        "; allowed by a dbt test: 'placed', 'completed', 'returned'")
        for line in out.splitlines()), out


def test_a_same_named_table_in_another_schema_takes_no_key(tmp_path):
    # raw.orders repeats every row: SUM double counts, but not because of the
    # join. The manifest's key is on main.orders, so raw.orders has none.
    import duckdb
    root = planted(tmp_path)
    con = duckdb.connect(str(root / "data" / "planted.duckdb"))
    con.execute("CREATE SCHEMA raw")
    con.execute("CREATE TABLE raw.orders AS SELECT * FROM orders UNION ALL "
                "SELECT * FROM orders")
    con.close()
    (root / "models" / "raw_revenue.sql").write_text(
        "select o.customer_id, sum(o.amount) as revenue from raw.orders o join "
        "(select distinct order_id from main.order_items) i on i.order_id = o.order_id "
        "group by o.customer_id\n", encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "models/raw_revenue.sql", "--json")
    assert code == 0
    assert [c["why"] for c in fanout(json.loads(out)) if c["metrics"].get("table")
            == "raw.orders"] == ["no confirmed key for raw.orders"]
    assert "raw.orders (" not in err
