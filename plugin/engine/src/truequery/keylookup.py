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
confirmed contracts first, then from the manifest (``result_keys``); keys
from schema YAML alone don't reach them (without a manifest the YAML
can't be tied to a relation).

Deterministic, cached per project. Offline, file-level evidence only.
A contract that fails validation, is a duplicate (a second file for the
same table), or is still a draft contributes nothing, so its keys can't
hide a finding (the receipt names invalid, duplicate, and draft contracts).
Unreadable YAML contributes nothing either; this index never breaks a check.
"""
import os

import yaml

from truequery import project as _project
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
        with open(path, encoding="utf-8") as handle:
            return yaml.safe_load(handle)
    except (OSError, ValueError, yaml.YAMLError):
        return None


def _add(index, table, columns):
    key = frozenset(str(c).lower() for c in columns if isinstance(c, str))
    if key and key not in index.setdefault(table, []):
        index[table].append(key)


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
            _add(index, table, key if isinstance(key, list) else [key])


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
        index: dict[str, list[frozenset]] = {}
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
    return os.path.relpath(path, root) if _inside(path, root) else path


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
    if stale_check and os.path.isfile(os.path.join(project, "dbt_project.yml")):
        newer = dbtmanifest.stale(mpath, project, _project._read_yaml_file)
        if newer:
            notes.append(f"the dbt manifest {shown} is older than {newer}: its "
                         "tests are used as they were at the last `dbt parse`; "
                         "run `dbt parse` to bring it up to date")
    return found, notes, None


def _near(root: str, rel: str | None) -> str | None:
    if not rel or not isinstance(rel, str) or rel.startswith(("<", "inline")):
        return None
    return os.path.join(root, rel)


def _manifest_result_keys(found, contract: dict, sql: str | None,
                          dialect: str | None) -> dict[str, list[list[str]]]:
    """The manifest's keys the result checks may use with this query.

    A table a contract names (by any schema) takes none. The checks fall
    back from `raw.orders` to a bare `orders`, so when the query names a
    table by a schema the manifest doesn't know (`raw.orders` beside the
    model `main.orders`), the bare name lends no key: that table isn't the
    one the test is on."""
    taken = {name.rpartition(".")[2] for name in contract}
    mkeys = found.keys()
    strangers = {name.rpartition(".")[2] for name in _tables(sql, dialect)
                 if "." in name and name not in mkeys} if sql else set()
    return {name: [list(k) for k in keys] for name, keys in mkeys.items()
            if name.rpartition(".")[2] not in taken
            and not ("." not in name and name in strangers)}


def result_keys(root: str, rel: str | None, contracts: dict,
                manifest: str | None = None, sql: str | None = None,
                dialect: str | None = None) -> dict[str, list[list[str]]]:
    """Keys for the result checks: confirmed contracts' keys first, then
    the dbt manifest's (`_manifest_result_keys`). A manifest that can't be
    used adds nothing."""
    from truequery import resultcheck as RC
    keys = RC.contract_keys(contracts)
    found, _, _ = manifest_for(_near(root, rel), root, manifest, stale_check=False)
    if found is not None:
        keys.update(_manifest_result_keys(found, keys, sql, dialect))
    return keys


def manifest_lines(root: str, rel: str | None, sql: str, dialect: str,
                   contracts: dict, manifest: str | None = None
                   ) -> tuple[list[str], str | None]:
    """For `verify --query`: (lines to print, error). The lines are the
    manifest's notes, then which tables the query reads take their key
    from it."""
    found, notes, error = manifest_for(_near(root, rel), root, manifest)
    if error or found is None:
        return notes, error
    from truequery import resultcheck as RC
    mkeys = _manifest_result_keys(found, RC.contract_keys(contracts), sql, dialect)
    used = []
    for name in _tables(sql, dialect):
        key = mkeys.get(name) or mkeys.get(name.rpartition(".")[2])
        if key and (name, key[0]) not in used:
            used.append((name, key[0]))
    if used:
        shown = _shown(found.path, root)
        notes.append(f"keys declared by the dbt manifest {shown} (its unique "
                     "tests; not enforced by the database): " + ", ".join(
                         f"{n} ({', '.join(k)})" for n, k in used))
    return notes, None


def _tables(sql: str, dialect: str) -> list[str]:
    """The tables a query names, lowercase, as written (`main.orders`)."""
    try:
        import sqlglot
        from sqlglot import exp
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:  # noqa: BLE001 - no names, no line
        return []
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    out: list[str] = []
    for t in tree.find_all(exp.Table):
        name = ".".join(p for p in (t.catalog, t.db, t.name) if p).lower()
        if name and name not in ctes and name not in out:
            out.append(name)
    return out
