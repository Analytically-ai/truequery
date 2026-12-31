"""Declared-key index: the first consumer of contracts/.

Maps a relation name (lowercased) to its candidate keys. Each candidate
is a frozenset of columns that is unique on its own; a relation may
have several (a surrogate id and a natural key). Sources:

- ``contracts/<table>.yaml``: every ``keys:`` entry is one candidate
  (a nested list such as ``[currency, rate_date]`` is one composite
  candidate), and
- dbt schema YAML under a ``models`` tree: each column with a
  ``unique`` test, and each model-level
  ``unique_combination_of_columns`` test, and
- the dbt project's ``target/manifest.json`` (``dbtmanifest.py``): the
  same two tests on models, seeds, snapshots and sources, under the
  relation dbt resolves them to.

The result checks (``verify --query`` and the hook) take keys from
confirmed contracts first, then from the database's own primary and
unique keys, then from the manifest (``result_keys``), each manifest key
only for a name that resolves on the connection to the relation the test
is on, then from measured facts (``MeasuredKeys``: re-confirmed on the data
before any verdict rests on one); keys from schema YAML alone don't reach
them (without a manifest the YAML can't be tied to a relation).

Deterministic, cached per project. Offline, file-level evidence only.
A contract that fails validation, is a duplicate (a second file for the
same table), or is still a draft contributes nothing, so its keys can't
hide a finding (the receipt names invalid, duplicate, and draft contracts).
Unreadable YAML contributes nothing either; this index never breaks a check.
"""
import os
import time

import yaml

from truequery import project as _project
from truequery import projectread as PR
from truequery.project import (
    SKIP_DIRS,
    ContextError,
    is_draft_contract,
    load_config,
    load_contracts_reporting,
    load_metrics_reporting,
)

_CACHE: dict[tuple, dict[str, list[frozenset]]] = {}
_CONTEXT_CACHE: dict[tuple, dict] = {}


# The static checker runs in the hooks on every edit: a manifest larger
# than this is left to `verify --query` and `truequery dbt facts`.
STATIC_MAX_BYTES = 20_000_000


def clear_cache() -> None:
    """Forget what was read: each run reads contracts, metrics and dbt YAML
    once, and a later run in the same process sees later edits."""
    _CACHE.clear()
    _CONTEXT_CACHE.clear()


def _read_yaml(path):
    try:
        with PR.open_text(path) as handle:
            return yaml.safe_load(handle)
    except (OSError, ValueError, yaml.YAMLError):
        return None


class DeclaredKeys(dict):
    """{relation: [frozenset key, ...]}, the keys the offline checks may
    trust, with where each came from (`sources[(relation, key)]`:
    "contract" or "dbt", for a dbt schema YAML test or the manifest's).
    A static result cleared only by one of them says so (`declared
    clears`), and `verify --query` checks it on the data first."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sources: dict = {}

    def source(self, table: str, key) -> str:
        return self.sources.get((table, frozenset(key)), "dbt")


def _add(index, table, columns, source="dbt"):
    key = frozenset(str(c).lower() for c in columns if isinstance(c, str))
    if key and key not in index.setdefault(table, []):
        index[table].append(key)
        if isinstance(index, DeclaredKeys):
            index.sources.setdefault((table, key), source)


def _test_entries(spec):
    """(name, args) for each test on a model or column (dbt >= 1.8
    spells `tests:` as `data_tests:`)."""
    for test in (spec.get("tests") or []) + (spec.get("data_tests") or []):
        if isinstance(test, str):
            yield test, {}
        elif isinstance(test, dict):
            for name, args in test.items():
                yield str(name), args if isinstance(args, dict) else {}


def _from_contracts(root, index):
    # Share load_contracts_reporting so one rule holds everywhere: the
    # first valid contract for a table (sorted by file name) is the
    # contract, while invalid, duplicate, and draft contracts add no keys.
    contracts, _ = load_contracts_reporting(root)
    for table, contract in sorted(contracts.items()):
        if is_draft_contract(contract):
            continue
        for key in contract["keys"]:
            _add(index, table, key if isinstance(key, list) else [key],
                 "contract")


def _from_dbt_yaml(path, index):
    doc = _read_yaml(path)
    if not isinstance(doc, dict):
        return
    for model in doc.get("models") or []:
        if not isinstance(model, dict) or not model.get("name"):
            continue
        table = str(model["name"]).lower()
        for name, args in _test_entries(model):
            # A model-level unique test without a column list pins nothing.
            if name.split(".")[-1] == "unique_combination_of_columns":
                _add(index, table, args.get("combination_of_columns") or [])
        for col in model.get("columns") or []:
            if not isinstance(col, dict) or not col.get("name"):
                continue
            if any(name.split(".")[-1] == "unique"
                   for name, _ in _test_entries(col)):
                _add(index, table, [col["name"]])


def _nearest(path, test):
    """Nearest ancestor directory of path for which test(dir) holds."""
    directory = os.path.dirname(os.path.abspath(path))
    while True:
        if test(directory):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def _project_root(path):
    """Nearest ancestor with a project marker, or None: without one we
    don't walk the disk looking for keys (they'd belong to someone else)."""
    if not path or path == "<input>":
        return None
    markers = ("contracts", "dbt_project.yml", "DATA.md")
    return _nearest(path, lambda d: any(
        os.path.exists(os.path.join(d, m)) for m in markers))


def _models_ymls(root):
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        # A nested dbt project is a different project: its keys aren't ours.
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".")
            and not os.path.isfile(os.path.join(dirpath, d, "dbt_project.yml")))
        parts = os.path.relpath(dirpath, root).split(os.sep)
        if dirpath != root and "models" not in parts:
            continue
        found += [os.path.join(dirpath, name) for name in sorted(filenames)
                  if name.endswith((".yml", ".yaml"))]
    return found


def declared_keys_for(path, root=None):
    """{relation name -> [candidate key, ...]} for the project of path.

    contracts/ may sit above the dbt project (examples/shop/contracts
    next to dbt_repo/), so it is looked up on its own."""
    proj_root = _project_root(path)
    cdir = (_nearest(path, lambda d: os.path.isdir(os.path.join(d, "contracts")))
            if path and path != "<input>" else None)
    if cdir is None and root:
        cdir = _nearest(os.path.join(os.path.abspath(root), "_"),
                        lambda d: os.path.isdir(os.path.join(d, "contracts")))
    if proj_root is None and root:
        proj_root = _project_root(os.path.join(os.path.abspath(root), "_"))
    cache_key = (proj_root, cdir)
    if cache_key not in _CACHE:
        index: DeclaredKeys = DeclaredKeys()
        if cdir is not None:
            _from_contracts(cdir, index)
        for yml in _models_ymls(proj_root) if proj_root is not None else []:
            _from_dbt_yaml(yml, index)
        if proj_root is not None:
            found, _, _ = manifest_for(path if path and path != "<input>" else None,
                                       proj_root, max_bytes=STATIC_MAX_BYTES,
                                       stale_check=False)
            for table, keys in (found.keys() if found else {}).items():
                for key in keys:
                    _add(index, table, key)
        _CACHE[cache_key] = index
    return _CACHE[cache_key]


def declared_context_for(path, root=None) -> dict:
    """Return {contracts, metrics, bases} for the project of path (or root).

    Valid contracts (including status: draft contracts, whose findings carry
    draft provenance) and valid metrics are indexed by lowercased name.
    Invalid or duplicate files are ignored so they never poison checks.
    """
    markers = ("contracts", "metrics", "DATA.md")
    ctx_dir = (_nearest(path, lambda d: any(
        os.path.exists(os.path.join(d, m)) for m in markers))
        if path and path != "<input>" else None)
    if ctx_dir is None and root:
        ctx_dir = _nearest(
            os.path.join(os.path.abspath(root), "_"),
            lambda d: any(os.path.exists(os.path.join(d, m)) for m in markers))
    if ctx_dir is None:
        return {"contracts": {}, "metrics": {}, "bases": {}}
    cdir = (_nearest(path, lambda d: os.path.isdir(os.path.join(d, "contracts")))
            if path and path != "<input>" else None) or ctx_dir
    mdir = (_nearest(path, lambda d: os.path.isdir(os.path.join(d, "metrics")))
            if path and path != "<input>" else None) or ctx_dir
    ddir = (_nearest(path, lambda d: os.path.isfile(os.path.join(d, "DATA.md")))
            if path and path != "<input>" else None) or ctx_dir
    cache_key = (cdir, mdir, ddir)
    if cache_key not in _CONTEXT_CACHE:
        try:
            cfg = load_config(ddir)
        except ContextError:
            cfg = {}
        bases = (cfg or {}).get("bases") or {}
        raw_contracts, _ = load_contracts_reporting(cdir)
        raw_metrics, _ = load_metrics_reporting(mdir, contracts=raw_contracts)
        contracts_idx: dict[str, dict] = {}
        for key, contract in sorted(raw_contracts.items()):
            k_low = key.lower()
            contracts_idx[k_low] = contract
            short = k_low.split(".")[-1]
            contracts_idx.setdefault(short, contract)
            loc = contract.get("location")
            if isinstance(loc, dict) and loc.get("relation"):
                rel = str(loc["relation"]).lower()
                contracts_idx.setdefault(rel, contract)
                contracts_idx.setdefault(rel.split(".")[-1], contract)
        metrics_idx = {k.lower(): v for k, v in sorted(raw_metrics.items())}
        _CONTEXT_CACHE[cache_key] = {
            "root": cdir,
            "contracts": contracts_idx,
            "metrics": metrics_idx,
            "bases": bases if isinstance(bases, dict) else {},
        }
    return _CONTEXT_CACHE[cache_key]


# -- the dbt manifest ----------------------------------------------------------

def _manifest_at(path: str, max_bytes: int | None = None, shown: str | None = None):
    """Read one manifest. Every read goes through here, so `truequery mcp`'s
    root jail can refuse a manifest whose real path is outside the root."""
    from truequery import dbtmanifest
    return dbtmanifest.load_cached(path, max_bytes, shown)


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(root), os.path.abspath(path)]) \
            == os.path.abspath(root)
    except ValueError:
        return False


def dbt_project_dir(path: str | None, root: str) -> str | None:
    """The dbt project a file belongs to: the nearest folder with a
    dbt_project.yml from the file up to the root (never above it), else the
    root when it is one."""
    if path:
        directory = os.path.dirname(os.path.abspath(path))
        while _inside(directory, root):
            if os.path.isfile(os.path.join(directory, "dbt_project.yml")):
                return directory
            parent = os.path.dirname(directory)
            if parent == directory or directory == os.path.abspath(root):
                break
            directory = parent
    if os.path.isfile(os.path.join(root, "dbt_project.yml")):
        return os.path.abspath(root)
    return None


def _shown(path: str, root: str) -> str:
    """A file inside the project as the other messages name it (`target/manifest.json`, with `/` on every OS)."""
    return os.path.relpath(path, root).replace(os.sep, "/") if _inside(path, root) else path


def manifest_for(path: str | None = None, root: str | None = None,
                 explicit: str | None = None, max_bytes: int | None = None,
                 stale_check: bool = True):
    """(manifest or None, notes, error) for a file of the project at root.

    `explicit` (`--dbt-manifest PATH`, relative to the root) is used as
    given; a problem with it is the `error`. Otherwise the manifest is the
    dbt project's own `<target-path>/manifest.json`: one that is missing
    says nothing, one that can't be used is a note. Notes also say when the
    manifest is older than a project file, and when its version is newer
    than TrueQuery was tested with."""
    from truequery import dbtmanifest
    root = os.path.abspath(root or ".")
    notes: list[str] = []
    if explicit:
        mpath = os.path.join(root, explicit)
        project = dbt_project_dir(mpath, root) or os.path.dirname(
            os.path.dirname(os.path.abspath(mpath)))
    else:
        project = dbt_project_dir(path, root)
        if project is None:
            return None, notes, None
        mpath = dbtmanifest.target_path(project, _project._read_yaml_file)
        if not os.path.lexists(mpath):
            return None, notes, None
    shown = _shown(mpath, root)
    try:
        found = _manifest_at(mpath, max_bytes, shown)
    except dbtmanifest.ManifestError as exc:
        if explicit:
            return None, notes, str(exc)
        return None, [f"the dbt manifest isn't used: {exc}"], None
    notes += found.warnings
    # Only a project inside the root is looked at for changes: the walk
    # never names a file outside it (dbtmanifest.stale stays inside the
    # project too).
    if stale_check and os.path.isfile(os.path.join(project, "dbt_project.yml")) \
            and _inside(os.path.realpath(project), os.path.realpath(root)):
        why = dbtmanifest.stale(mpath, project, _project._read_yaml_file, found)
        if why:
            notes.append(f"the dbt manifest {shown} {why}: its tests are used "
                         "as they were at the last `dbt parse`; run `dbt parse` "
                         "to bring it up to date")
    return found, notes, None


def _near(root: str, rel: str | None) -> str | None:
    if not rel or not isinstance(rel, str) or rel.startswith(("<", "inline")):
        return None
    return os.path.join(root, rel)


class CatalogReads:
    """The catalog reads sent to tell which table a name in the query is
    (`_resolve`), for a key from the dbt manifest or the measured facts.
    Each is one of the result checks' extra queries: it counts in their
    budget (`Runner.max_probes`), and each that returns is listed in the
    evidence's `queries`. Reads sent before the checks start (the
    manifest's) are kept here until `Runner.adopt` counts them; after that,
    the runner counts each as it goes, and a read past the budget isn't
    sent (the name then lends no key)."""

    def __init__(self) -> None:
        self.before: list[dict | None] = []
        self.runner = None

    def read(self, purpose: str, call):
        if self.runner is not None:
            return self.runner.catalog_read(purpose, call)
        t0 = time.monotonic()
        try:
            result = call()
        except Exception:
            self.before.append(None)     # sent, didn't return
            raise
        self.before.append({"purpose": purpose, "bytes_scanned": None,
                            "duration_ms": round((time.monotonic() - t0) * 1000, 1)})
        return result


def _read(reads, purpose: str, call):
    return call() if reads is None else reads.read(purpose, call)


def _resolve(adapter, node, seen: dict,
             reads: CatalogReads | None = None) -> tuple[str | None, str, str] | None:
    """(database or None, schema, table) that a table as the query writes
    it names on this connection, as the database resolves it; None when it
    names no table there (or it can't be told). Catalog only: each read
    counts in `reads`."""
    from truequery import resultcheck as RC
    kind = getattr(adapter, "dialect", None)
    label = RC.table_label(node)
    try:
        if kind in ("postgres", "mysql"):
            # A bare name through Postgres's search_path, or in MySQL's
            # current database.
            found = _read(reads, f"key lookup: which table {label} is",
                          lambda: adapter.resolve_relation(RC.relation_sql(node, kind)))
            if not found:
                return None
            schema, _, table = found.rpartition(".")
            return None, schema, table
        written = node.args.get("db")
        schema = written.name if written is not None and written.name else "main"
        if kind == "sqlite":
            if schema.lower() != "main" or node.args.get("catalog") is not None:
                return None   # an attached file: not this connection's
            database = None
        elif kind == "duckdb":
            # A fresh connection: a bare name is in `main` of the open file.
            if "database" not in seen:     # once per query
                seen["database"] = _read(
                    reads, "key lookup: the open database's name",
                    lambda: adapter.execute_readonly(
                        "SELECT current_database()", max_rows=1,
                        timeout_ms=5_000).rows[0][0])
            database = seen["database"]
            catalog = node.args.get("catalog")
            if catalog is not None and catalog.name.lower() != str(database).lower():
                return None
        else:
            return None
        metas = _read(reads, f"key lookup: which table {label} is",
                      lambda: adapter.introspect_schema(schema=schema,
                                                        tables=[node.name]))
        for meta in metas:
            got_schema, _, got = meta.relation.rpartition(".")
            if got_schema.lower() == schema.lower() and got.lower() == node.name.lower():
                return database, got_schema, got
    except Exception:  # noqa: BLE001 - not resolved: the manifest lends nothing
        return None
    return None


def _same(a: str | None, b: str | None, exact: bool) -> bool:
    if a is None or b is None:
        return True    # one side doesn't say: only the other parts decide
    return a == b if exact else a.lower() == b.lower()


def _manifest_result_keys(found, contract: dict, sql: str | None,
                          dialect: str | None, adapter=None,
                          reads: CatalogReads | None = None) -> dict[str, list[list[str]]]:
    """The manifest's keys the result checks may use with this query, by
    the name the query writes (lowercase, as the checks look it up).

    A table lends a relation's key only when the name the query writes
    resolves, on this connection, to the relation the test is on: the same
    schema and table (and database, where the connection says which). So
    `orders` that the database resolves to `main.orders` takes no key from
    a model built as `analytics.orders`. On Postgres the names must match
    exactly, as dbt quotes them (`"Big_Orders"` isn't `big_orders`). A
    table a contract names (by any schema) takes none. Without a
    connection, nothing resolves and nothing is lent."""
    from truequery import resultcheck as RC
    if adapter is None or not sql:
        return {}
    taken = {name.rpartition(".")[2] for name in contract}
    by_relation = found.relation_keys()
    exact = getattr(adapter, "dialect", None) == "postgres"
    resolved: dict[str, set] = {}
    seen: dict = {}
    for node in _table_nodes(sql, dialect):
        label = RC.table_label(node).lower()
        if label.rpartition(".")[2] in taken:
            continue
        where = _resolve(adapter, node, seen, reads)
        matches = set() if where is None else {
            rel.unique_id for rel in by_relation
            if _same(rel.name, where[2], exact) and rel.schema is not None
            and _same(rel.schema, where[1], exact)
            and _same(rel.database, where[0], exact)}
        resolved.setdefault(label, set()).add(
            next(iter(matches)) if len(matches) == 1 else None)
    keys = {rel.unique_id: k for rel, k in by_relation.items()}
    return {label: [list(k) for k in keys[uid]]
            for label, uids in resolved.items()
            if len(uids) == 1 and (uid := next(iter(uids))) is not None}


def result_keys(root: str, rel: str | None, contracts: dict,
                manifest: str | None = None, sql: str | None = None,
                dialect: str | None = None, adapter=None,
                connection: str | None = None, connections: dict | None = None):
    """Keys for the result checks (a `resultcheck.KeyIndex`): confirmed
    contracts' keys first; after the database's own keys, the dbt
    manifest's (`_manifest_result_keys`), then the keys measured by
    `truequery init --from-db --measure` (`MeasuredKeys`, read only when
    a table has no other key). A manifest that can't be used adds nothing,
    and so do facts that can't be read."""
    from truequery import resultcheck as RC
    keys = RC.KeyIndex(RC.contract_keys(contracts))
    # The catalog reads below count in the checks' budget (`Runner.adopt`).
    keys.catalog = CatalogReads()
    found, _, _ = manifest_for(_near(root, rel), root, manifest, stale_check=False)
    if found is not None:
        keys.later.append((RC.DBT, _manifest_result_keys(
            found, keys, sql, dialect, adapter, keys.catalog)))
    if adapter is not None and sql and connection and connections:
        keys.later.append((RC.MEASURED, MeasuredKeys(
            root, connection, connections, sql, dialect, adapter, keys,
            keys.catalog)))
    return keys


class MeasuredKeys:
    """The keys measured for the tables a query reads, by the name the
    query writes (lowercase), as a mapping the result checks look names up
    in. The facts file is read the first time a name is asked for: only
    for a table no contract, the database or the dbt manifest gives a key.

    Read only: the facts file (`facts.json`) of the store of the database
    the connection resolves to, and in it only each table's measured keys,
    when they were measured and the row count then. Never a value field,
    never a build's progress, never a write. A name is looked up the way
    the connection resolves it (`_resolve`), so a same-named table in
    another schema, or another file, never lends its measured key. A table
    a contract names takes none. Each `info` holds `at` (when), `rows` (the
    row count then) and `all_rows`."""

    def __init__(self, root, connection, connections, sql, dialect, adapter,
                 contract, reads: CatalogReads | None = None):
        self._args = (root, connection, connections, sql, dialect, adapter,
                      {name.rpartition(".")[2] for name in contract})
        self._reads = reads
        self._keys: dict | None = None
        self.info: dict[str, dict] = {}

    def get(self, name: str, default=None):
        if self._keys is None:
            try:
                self._keys = self._load(*self._args)
            except Exception:  # noqa: BLE001 - facts that can't be read add nothing
                self._keys = {}
        return self._keys.get(name, default)

    def _load(self, root, connection, connections, sql, dialect, adapter, taken):
        from truequery import facts as F
        from truequery import resultcheck as RC
        kind = getattr(adapter, "dialect", None)
        if kind not in ("sqlite", "mysql"):
            return {}     # measuring covers SQLite and MySQL only
        # No facts for this connection: nothing to look up, and no catalog
        # read is sent.
        anchor = F.resolve(root, connection, connections, any_schema=True,
                           must_exist=False)
        if not any(store.facts() for store in F.stores_for(anchor)):
            return {}
        docs: dict[str, dict] = {}
        found: dict[str, set] = {}
        seen: dict = {}
        for node in _table_nodes(sql, dialect):
            label = RC.table_label(node).lower()
            if label.rpartition(".")[2] in taken:
                continue
            where = _resolve(adapter, node, seen, self._reads)
            entry, relation = None, None
            if where is not None:
                _, schema, table = where
                try:
                    target = F.resolve(root, connection, connections,
                                       schema=None if kind == "sqlite" else schema,
                                       must_exist=False)
                    if target.id not in docs:
                        docs[target.id] = F.Store(target.id, root).facts()
                except F.FactsError:
                    docs.setdefault("", {})
                    target = None
                tables = (docs.get(target.id) if target else None) or {}
                tables = tables.get("tables") or {}
                relation = f"{schema}.{table}"
                entry = tables.get(relation) or next(
                    (e for r, e in sorted(tables.items())
                     if r.lower() == relation.lower()), None)
            measured = entry.get("measured") if isinstance(entry, dict) else None
            keys = (measured or {}).get("keys") or []
            ok = (isinstance(measured, dict) and isinstance(measured.get("at"), str)
                  and isinstance(measured.get("rows"), int) and keys
                  and not entry.get("not_measured"))
            found.setdefault(label, set()).add(relation if ok else None)
            if ok:
                self.info.setdefault(label, {
                    "at": measured["at"], "rows": measured["rows"],
                    "all_rows": measured.get("all_rows") is not False,
                    "keys": [list(k) for k in keys if isinstance(k, list) and k]})
        # A name that resolves to two tables, or has no facts, lends nothing.
        out = {}
        for label, relations in found.items():
            if len(relations) == 1 and None not in relations and label in self.info:
                out[label] = self.info[label]["keys"]
            else:
                self.info.pop(label, None)
        return out


def manifest_lines(root: str, rel: str | None, sql: str, dialect: str,
                   contracts: dict, manifest: str | None = None
                   ) -> tuple[list[str], str | None]:
    """For `verify --query`, before the run: (the manifest's notes, error).
    Which keys it gave is said after the checks (`key_lines`)."""
    found, notes, error = manifest_for(_near(root, rel), root, manifest)
    if error or found is None:
        return notes, error
    return notes, None


def key_lines(root: str, rel: str | None, checks, manifest: str | None = None,
              stale: bool = False) -> list[str]:
    """After the checks: one line naming the tables whose key came from the
    dbt manifest, and (with `stale`) the manifest's own notes, such as its
    being older than the project's files. Nothing when no check used a
    manifest key."""
    from truequery import resultcheck as RC
    used: list[str] = []
    for c in checks:
        m = c.metrics or {}
        if m.get("key_source") == RC.DBT and m.get("table") and m.get("key"):
            text = f"{m['table']} ({', '.join(m['key'])})"
            if text not in used:
                used.append(text)
    if not used:
        return []
    found, notes, _ = manifest_for(_near(root, rel), root, manifest,
                                   stale_check=stale)
    if found is None:
        return []
    return (notes if stale else []) + [
        f"keys declared by the dbt manifest {_shown(found.path, root)} (its "
        "unique tests; not enforced by the database): " + ", ".join(used)]


def _table_nodes(sql: str, dialect: str | None) -> list:
    """The tables a query reads (not its CTEs), as parsed."""
    try:
        import sqlglot
        from sqlglot import exp
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001 - no names, no keys
        return []
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    return [t for t in tree.find_all(exp.Table)
            if t.name and not (t.args.get("db") is None and t.name.lower() in ctes)]
