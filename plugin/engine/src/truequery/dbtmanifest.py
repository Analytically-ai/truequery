"""A dbt project's `target/manifest.json`: its tests become declared facts.

`dbt parse` (or any dbt command) writes the manifest. It holds every test
dbt knows of, with the relation each one runs on as dbt resolves it
(`database.schema.alias`; a source's `database.schema.identifier`). This
module reads it, offline, without importing dbt, and maps each test node
to one declared fact or to one reason it isn't used:

- `unique` -> a key; `dbt_utils.unique_combination_of_columns` -> a key of
  several columns;
- `not_null` -> not null;
- `relationships` -> a link, column to the target's field;
- `accepted_values` -> the allowed values (the project's own text, never
  data: shown on stdout, kept out of evidence and receipts).

A fact here is *declared*: the team wrote the test. It was never checked
against the data by TrueQuery, and dbt doesn't enforce it.

Manifest versions: v10 (dbt 1.6), v11 (dbt 1.7) and v12 (dbt 1.12) were
read from real `dbt parse` runs; an older one is refused, a newer one is
read with a warning that names its version.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

from truequery import projectread as PR

MIN_VERSION = 10
TESTED_VERSIONS = (10, 11, 12)

# Why a test node gives no fact, the first that applies, in this order
# (a test dbt turned off in its config but kept among the nodes is
# `disabled` when nothing before it applies).
DISABLED = "disabled"
SINGULAR = "singular test"
NO_FACT = "no fact for this test"
WARN_ONLY = "warn only"
WHERE = "where filter"
THRESHOLD = "threshold changed"
EXPRESSION = "test on an expression"
NOT_PLAIN = "values not plain text"
NO_TARGET = "target not found"
NO_NODE = "tested node not found"
REASONS = (DISABLED, SINGULAR, NO_FACT, WARN_ONLY, WHERE, THRESHOLD,
           EXPRESSION, NOT_PLAIN, NO_TARGET, NO_NODE)
UNIT_TEST = "unit test"

KEY, NOT_NULL, LINK, ALLOWED = "key", "not null", "link", "allowed values"
FACT_KINDS = (KEY, NOT_NULL, LINK, ALLOWED)

_BUILTIN = {"unique": KEY, "not_null": NOT_NULL, "relationships": LINK,
            "accepted_values": ALLOWED}
_DEFAULTS = {"fail_calc": "count(*)", "warn_if": "!= 0", "error_if": "!= 0"}
_RELATION_TYPES = ("model", "seed", "snapshot")
_VERSION = re.compile(r"/manifest/v(\d+)\.json\s*$")
_PLAIN = re.compile(r'[A-Za-z_][A-Za-z0-9_$]*|"(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\]')
_CALL = re.compile(r"^\s*(?:\{\{\s*get_where_subquery\(\s*)?(ref|source)\s*\((.*)\)"
                   r"\s*(?:\)\s*\}\})?\s*$", re.S)
_ARG = re.compile(r"""\s*(?:(\w+)\s*=\s*)?(?:'([^']*)'|"([^"]*)"|([\w.]+))\s*(?:,|$)""")


class ManifestError(Exception):
    """The manifest can't be used. The message names the file, never
    its content."""


@dataclass(frozen=True)
class Relation:
    unique_id: str
    database: str | None
    schema: str | None
    name: str

    @property
    def qualified(self) -> str:
        return ".".join(p for p in (self.database, self.schema, self.name) if p)

    def forms(self) -> list[str]:
        """The names a query can call it by, longest first, lowercase."""
        parts = [p for p in (self.database, self.schema, self.name) if p]
        return [".".join(parts[i:]).lower() for i in range(len(parts))]


@dataclass
class TestFact:
    """One test node and what it says, or why it says nothing here."""
    unique_id: str
    test: str                       # `unique`, `dbt_utils.…`, `singular`
    fact: str | None = None         # one of FACT_KINDS when mapped
    reason: str | None = None       # one of REASONS when unused
    relation: Relation | None = None
    columns: tuple[str, ...] = ()
    to: Relation | None = None
    to_columns: tuple[str, ...] = ()
    values: tuple = ()
    file: str = ""
    detail: str = ""

    @property
    def mapped(self) -> bool:
        return self.fact is not None

    def as_dict(self) -> dict:
        out: dict = {"unique_id": self.unique_id, "test": self.test,
                     "status": "mapped" if self.mapped else "unused"}
        if self.mapped:
            out["fact"] = self.fact
        else:
            out["reason"] = self.reason
            if self.detail:
                out["detail"] = self.detail
        if self.relation is not None:
            out["relation"] = self.relation.qualified
        if self.columns:
            out["columns"] = list(self.columns)
        if self.to is not None:
            out["to"] = {"relation": self.to.qualified,
                         "columns": list(self.to_columns)}
        if self.mapped and self.fact == ALLOWED:
            out["values"] = list(self.values)
        if self.file:
            out["file"] = self.file
        return out


@dataclass
class Manifest:
    path: str
    version: int
    dbt_version: str
    project: str
    tests: list[TestFact] = field(default_factory=list)
    unit_tests: list[str] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # The root project's model, seed and snapshot files, as the manifest
    # names them (relative to the project): one that is gone means the
    # manifest is out of date.
    files: list[str] = field(default_factory=list)

    def mapped(self, kind: str | None = None) -> list[TestFact]:
        return [t for t in self.tests if t.mapped and (kind is None or t.fact == kind)]

    def unused(self) -> list[TestFact]:
        return [t for t in self.tests if not t.mapped]

    def keys(self) -> dict[str, list[list[str]]]:
        """{name, lowercase: [key, ...]}, one-column keys first. Each
        relation is under every name a query can use for it
        (`db.schema.name`, `schema.name`, `name`) that no other relation
        in the manifest shares: a bare `orders` naming both a model and a
        source lends neither its key."""
        claimed: dict[str, set[str]] = {}
        for rel in self.relations:
            for form in rel.forms():
                claimed.setdefault(form, set()).add(rel.unique_id)
        out: dict[str, list[list[str]]] = {}
        for rel, keys in self.relation_keys().items():
            for form in rel.forms():
                if claimed.get(form) == {rel.unique_id}:
                    out[form] = keys
        return out

    def relation_keys(self) -> dict[Relation, list[list[str]]]:
        """{relation: [key, ...]} for every relation a unique test is on,
        one-column keys first."""
        by_rel: dict[str, list[list[str]]] = {}
        rels: dict[str, Relation] = {}
        for t in self.mapped(KEY):
            cols = [_unquote(c) for c in t.columns]
            keys = by_rel.setdefault(t.relation.unique_id, [])
            if cols not in keys:
                keys.append(cols)
            rels[t.relation.unique_id] = t.relation
        for keys in by_rel.values():
            keys.sort(key=lambda k: (len(k), [c.lower() for c in k]))
        return {rels[uid]: by_rel[uid] for uid in sorted(by_rel)}

    def counts(self) -> dict:
        reasons = {r: 0 for r in REASONS}
        for t in self.unused():
            reasons[t.reason] += 1
        return {"tests": len(self.tests), "mapped": len(self.mapped()),
                "unused": len(self.unused()),
                "by_fact": {k: len(self.mapped(k)) for k in FACT_KINDS},
                "by_reason": reasons, "unit_tests": len(self.unit_tests)}


# -- reading ----------------------------------------------------------------------

def version_of(doc: dict) -> int | None:
    meta = doc.get("metadata") if isinstance(doc, dict) else None
    url = meta.get("dbt_schema_version") if isinstance(meta, dict) else None
    m = _VERSION.search(url) if isinstance(url, str) else None
    return int(m.group(1)) if m else None


def load(path: str, max_bytes: int | None = None, shown: str | None = None) -> Manifest:
    """Read and map one manifest. Raises ManifestError."""
    shown = shown or path
    try:
        size = os.path.getsize(path)
        if max_bytes is not None and size > max_bytes:
            raise ManifestError(
                f"{shown} is {size / 1e6:,.0f} MB, more than the "
                f"{max_bytes / 1e6:,.0f} MB read here; `truequery dbt facts` "
                "and `truequery verify --query` read it")
        doc = json.loads(PR.read_bytes(
            path, limit=max_bytes if max_bytes is not None else 1 << 40))
    except ManifestError:
        raise
    except FileNotFoundError:
        raise ManifestError(f"{shown}: no such file") from None
    except IsADirectoryError:
        raise ManifestError(f"{shown} is a folder, not a manifest") from None
    except PR.NotRegularFile:
        raise ManifestError(f"{shown} is not a regular file") from None
    except (OSError, ValueError, RecursionError) as exc:
        raise ManifestError(f"{shown} can't be read as JSON "
                            f"({type(exc).__name__})") from None
    version = version_of(doc)
    if version is None or not isinstance(doc.get("nodes"), dict):
        raise ManifestError(f"{shown} isn't a dbt manifest (no manifest "
                            "version in its metadata)")
    if version < MIN_VERSION:
        raise ManifestError(
            f"{shown} is manifest v{version}, older than v{MIN_VERSION} "
            "(dbt 1.6), which TrueQuery reads: run `dbt parse` with dbt 1.6 "
            "or later")
    meta = doc.get("metadata") or {}
    out = Manifest(path=path, version=version,
                   dbt_version=str(meta.get("dbt_version") or "unknown"),
                   project=str(meta.get("project_name") or ""))
    if version > max(TESTED_VERSIONS):
        out.warnings.append(
            f"{shown} is manifest v{version} (dbt {out.dbt_version}); TrueQuery "
            f"was tested with v{min(TESTED_VERSIONS)} to v{max(TESTED_VERSIONS)}, "
            "so it reads it as those, and a test it can't read is listed as unused")
    _map(doc, out)
    return out


_CACHE: dict[tuple, Manifest] = {}


def load_cached(path: str, max_bytes: int | None = None,
                shown: str | None = None) -> Manifest:
    """`load`, once per file version (path, size, modification time)."""
    try:
        st = os.stat(path)
        key = (os.path.realpath(path), st.st_size, st.st_mtime_ns, max_bytes, shown)
    except OSError:
        return load(path, max_bytes, shown)
    if key not in _CACHE:
        if len(_CACHE) > 8:
            _CACHE.clear()
        _CACHE[key] = load(path, max_bytes, shown)
    return _CACHE[key]


# -- mapping ----------------------------------------------------------------------

def _dicts(value) -> dict:
    return value if isinstance(value, dict) else {}


def _relation(uid: str, node: dict) -> Relation | None:
    rtype = node.get("resource_type")
    if rtype == "source":
        name = node.get("identifier") or node.get("name")
    elif rtype in _RELATION_TYPES:
        if _dicts(node.get("config")).get("materialized") == "ephemeral":
            return None
        name = node.get("alias") or node.get("name")
    else:
        return None
    if not isinstance(name, str) or not name:
        return None
    db, schema = node.get("database"), node.get("schema")
    return Relation(uid, db if isinstance(db, str) and db else None,
                    schema if isinstance(schema, str) and schema else None, name)


class _Index:
    """The enabled nodes and sources a test can be on or point at."""

    def __init__(self, doc: dict):
        self.root_project = str(_dicts(doc.get("metadata")).get("project_name") or "")
        self.nodes = _dicts(doc.get("nodes"))
        self.sources = _dicts(doc.get("sources"))
        self.relations: dict[str, Relation] = {}
        for uid, node in list(self.nodes.items()) + list(self.sources.items()):
            if isinstance(node, dict):
                rel = _relation(uid, node)
                if rel is not None:
                    self.relations[uid] = rel

    def ref(self, args: list[tuple[str | None, str]], package: str) -> str | None:
        positional = [v for k, v in args if k is None]
        version = next((v for k, v in args if k in ("v", "version")), None)
        if not positional or len(positional) > 2:
            return None
        pkg, name = (positional if len(positional) == 2 else (None, positional[0]))
        found = [uid for uid, n in self.nodes.items() if isinstance(n, dict)
                 and n.get("resource_type") in _RELATION_TYPES
                 and n.get("name") == name and (pkg is None or n.get("package_name") == pkg)]
        if len(found) > 1:
            if version is not None:
                found = [u for u in found if str(self.nodes[u].get("version")) == version]
            else:
                latest = [u for u in found if self.nodes[u].get("version") is not None
                          and str(self.nodes[u].get("version"))
                          == str(self.nodes[u].get("latest_version"))]
                found = latest or found
        if len(found) > 1:
            # As dbt looks a ref up: the root project first, then the
            # package the calling node is in.
            for first in (self.root_project, package):
                own = [u for u in found if self.nodes[u].get("package_name") == first]
                if own:
                    found = own
                    break
        return found[0] if len(found) == 1 else None

    def source(self, args: list[tuple[str | None, str]], package: str) -> str | None:
        positional = [v for k, v in args if k is None]
        if len(positional) != 2:
            return None
        src, table = positional
        found = [uid for uid, s in self.sources.items() if isinstance(s, dict)
                 and s.get("source_name") == src and s.get("name") == table]
        if len(found) > 1:
            for first in (self.root_project, package):
                own = [u for u in found if self.sources[u].get("package_name") == first]
                if own:
                    found = own
                    break
        return found[0] if len(found) == 1 else None

    def call(self, text, package: str) -> str | None:
        """The node a `ref(…)`/`source(…)` text names, or None."""
        if not isinstance(text, str):
            return None
        m = _CALL.match(text)
        if not m:
            return None
        args = _args(m.group(2))
        if args is None:
            return None
        return (self.ref if m.group(1) == "ref" else self.source)(args, package)


def _args(text: str) -> list[tuple[str | None, str]] | None:
    out, pos = [], 0
    text = text.strip()
    while pos < len(text):
        m = _ARG.match(text, pos)
        if not m or m.end() == pos:
            return None
        out.append((m.group(1), next(g for g in m.groups()[1:] if g is not None)))
        pos = m.end()
    return out


def _plain(column) -> bool:
    return isinstance(column, str) and bool(_PLAIN.fullmatch(column.strip()))


def _unquote(column: str) -> str:
    c = column.strip()
    if len(c) > 1 and c[0] + c[-1] in ('""', "``", "[]"):
        return c[1:-1].replace('""', '"') if c[0] == '"' else c[1:-1]
    return c


def _norm(text) -> str:
    return " ".join(str(text).lower().split())


def _test_name(meta: dict) -> str:
    name = str(meta.get("name") or "")
    ns = meta.get("namespace")
    return f"{ns}.{name}" if ns else name


def _map(doc: dict, out: Manifest) -> None:
    index = _Index(doc)
    out.relations = sorted(index.relations.values(), key=lambda r: r.unique_id)
    for uid, node in sorted(index.nodes.items()):
        if isinstance(node, dict) and node.get("resource_type") == "test":
            out.tests.append(_one(uid, node, index, disabled=False))
    for uid, entries in sorted(_dicts(doc.get("disabled")).items()):
        if isinstance(entries, list) and entries and isinstance(entries[0], dict) \
                and entries[0].get("resource_type") == "test":
            out.tests.append(_one(uid, entries[0], index, disabled=True))
    out.unit_tests = sorted(_dicts(doc.get("unit_tests")))
    out.files = sorted({str(n["original_file_path"]) for n in index.nodes.values()
                        if isinstance(n, dict) and n.get("resource_type") in _RELATION_TYPES
                        and n.get("package_name") == index.root_project
                        and isinstance(n.get("original_file_path"), str)})


def _one(uid: str, node: dict, index: _Index, disabled: bool) -> TestFact:
    meta = _dicts(node.get("test_metadata"))
    kwargs = _dicts(meta.get("kwargs"))
    config = _dicts(node.get("config"))
    package = str(node.get("package_name") or "")
    fact = TestFact(uid, _test_name(meta) if meta.get("name") else "singular",
                    file=str(node.get("original_file_path") or ""))
    # What it is on, for every test the reader can place (also unused ones).
    on = node.get("attached_node") if isinstance(node.get("attached_node"), str) else None
    if on is None:
        on = index.call(kwargs.get("model"), package)
    fact.relation = index.relations.get(on) if on else None
    column = kwargs.get("column_name", node.get("column_name"))
    if isinstance(column, str):
        fact.columns = (column,)

    def unused(reason: str, detail: str = "") -> TestFact:
        fact.reason, fact.detail = reason, detail
        return fact

    if disabled:
        return unused(DISABLED)
    if not meta.get("name"):
        return unused(SINGULAR)
    name, ns = str(meta["name"]), meta.get("namespace")
    if ns in (None, "dbt") and name in _BUILTIN:
        kind = _BUILTIN[name]
    elif ns == "dbt_utils" and name == "unique_combination_of_columns":
        kind = KEY
    else:
        return unused(NO_FACT, fact.test)
    if str(config.get("severity") or "error").lower() == "warn":
        return unused(WARN_ONLY)
    where = config.get("where")
    if isinstance(where, str) and where.strip():
        return unused(WHERE)
    changed = [k for k, default in _DEFAULTS.items()
               if config.get(k) is not None and _norm(config[k]) != _norm(default)]
    if changed:
        return unused(THRESHOLD, ", ".join(changed))
    if name == "unique_combination_of_columns":
        combo = kwargs.get("combination_of_columns")
        if not isinstance(combo, list) or not combo or not all(map(_plain, combo)):
            return unused(EXPRESSION)
        fact.columns = tuple(str(c).strip() for c in combo)
    elif not _plain(column):
        return unused(EXPRESSION)
    else:
        fact.columns = (column.strip(),)
    if kind == LINK:
        target = kwargs.get("field")
        if not _plain(target):
            return unused(EXPRESSION, "field")
        to = _link_target(node, on, index.call(kwargs.get("to"), package))
        if to is None or to not in index.relations:
            return unused(NO_TARGET)
        fact.to, fact.to_columns = index.relations[to], (target.strip(),)
    if kind == ALLOWED:
        values = kwargs.get("values")
        if kwargs.get("quote") is False or not isinstance(values, list) or not all(
                isinstance(v, (str, int, float, bool)) for v in values):
            return unused(NOT_PLAIN)
        fact.values = tuple(values)
    if fact.relation is None:
        return unused(NO_NODE, "" if on is None else
                      "not enabled, or not built as a table")
    if config.get("enabled") is False:
        # dbt keeps a test it turned off among the nodes when what it
        # tests is off: never a fact, since dbt doesn't run it.
        return unused(DISABLED, "turned off in its config")
    fact.fact = kind
    return fact


def _link_target(node: dict, on: str | None, named: str | None) -> str | None:
    """The node a `relationships` test points at, as dbt resolved it: the
    one in its `depends_on` that isn't the tested node (the tested node
    itself for a link to its own table). `named` (the `to:` text read here)
    only picks among them."""
    deps = _dicts(node.get("depends_on")).get("nodes")
    if not isinstance(deps, list):
        return named
    deps = [d for d in deps if isinstance(d, str)]
    others = [d for d in deps if d != on]
    if len(others) == 1:
        return others[0]
    if not others:
        return on if named == on and on in deps else None
    return named if named in others else None


# -- where it is ------------------------------------------------------------------

def target_path(project_dir: str, read_yaml) -> str:
    """The manifest a dbt project writes: `<target-path>/manifest.json`,
    `target` unless dbt_project.yml names another plain folder."""
    doc = read_yaml(os.path.join(project_dir, "dbt_project.yml")) or {}
    folder = doc.get("target-path") if isinstance(doc, dict) else None
    if not isinstance(folder, str) or not folder.strip() or "{" in folder:
        folder = "target"
    return os.path.join(project_dir, folder.strip(), "manifest.json")


_SOURCE_PATHS = (("model-paths", "models"), ("seed-paths", "seeds"),
                 ("snapshot-paths", "snapshots"), ("test-paths", "tests"),
                 ("macro-paths", "macros"))
MAX_FILES_LOOKED_AT = 20_000
# A checkout or a copy writes the manifest and the files it was made from
# within moments of each other, in any order: that isn't an edit.
STALE_AFTER_S = 2.0


def _within(path: str, top: str) -> bool:
    try:
        return os.path.commonpath([path, top]) == top
    except ValueError:
        return False


def stale(manifest_path: str, project_dir: str, read_yaml,
          manifest: Manifest | None = None) -> str | None:
    """Why the manifest is out of date, as the end of a sentence about it
    (`is older than models/orders.sql`), or None: a project
    file or folder changed since it was written (a file added, edited,
    renamed or removed changes its folder), or a model, seed or snapshot
    file it lists is gone. Only the project's own files are looked at: a
    path in dbt_project.yml whose real place is outside the project, or a
    file listed with `..`, is skipped, so nothing outside is ever named."""
    try:
        made = os.stat(manifest_path).st_mtime
    except OSError:
        return None
    top = os.path.realpath(project_dir)
    doc = read_yaml(os.path.join(project_dir, "dbt_project.yml")) or {}
    doc = doc if isinstance(doc, dict) else {}
    seen = 0
    after = made + STALE_AFTER_S
    newest = {"file": (after, None), "folder": (after, None)}
    candidates = [os.path.join(project_dir, "dbt_project.yml")]
    for key, default in _SOURCE_PATHS:
        folders = doc.get(key, [default])
        for folder in folders if isinstance(folders, list) else [default]:
            if isinstance(folder, str) and "{" not in folder:
                candidates.append(os.path.join(project_dir, folder))

    def shown(p: str) -> str:
        return os.path.relpath(p, project_dir).replace(os.sep, "/")

    def found() -> str | None:
        if newest["file"][1]:
            return f"is older than {shown(newest['file'][1])}"
        if newest["folder"][1]:
            return (f"is older than the folder {shown(newest['folder'][1])} (a "
                    "file in it was added, renamed or removed)")
        return None

    for first in candidates:
        if not _within(os.path.realpath(first), top):
            continue
        single = os.path.isfile(first)
        walk = ([(os.path.dirname(first), [], [os.path.basename(first)])]
                if single else os.walk(first))   # never into a linked folder
        for dirpath, dirnames, filenames in walk:
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")
                                 and d not in ("target", "dbt_packages"))
            here = [] if single else [("folder", dirpath)]
            for kind, p in here + [("file", os.path.join(dirpath, f))
                                   for f in sorted(filenames)]:
                seen += 1
                if seen > MAX_FILES_LOOKED_AT:
                    return found()
                try:
                    at = os.lstat(p).st_mtime   # a link's own time, not its target's
                except OSError:
                    continue
                if at > newest[kind][0]:
                    newest[kind] = (at, p)
    if found():
        return found()
    for rel in (manifest.files if manifest is not None else [])[:MAX_FILES_LOOKED_AT]:
        parts = rel.replace("\\", "/").split("/")
        if os.path.isabs(rel) or ".." in parts:
            continue
        path = os.path.join(project_dir, *parts)
        if not _within(os.path.realpath(os.path.dirname(path)), top):
            continue
        if not os.path.lexists(path):
            return f"lists {'/'.join(parts)}, which is no longer in the project"
    return None


# -- `truequery dbt facts` ----------------------------------------------------------

_TITLES = ((KEY, "Keys"), (NOT_NULL, "Not null"), (LINK, "Links"),
           (ALLOWED, "Allowed values"))
DECLARED_LINE = ("Declared by the project's dbt tests: TrueQuery hasn't checked "
                 "them against the data, and the database doesn't enforce them.")


def _quoted(v) -> str:
    if isinstance(v, str):
        text = "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in v)
        return "'" + text.replace("'", "''") + "'"
    return str(v)


def _test_label(t: TestFact) -> str:
    parts = t.unique_id.split(".")
    return parts[2] if len(parts) > 2 else t.unique_id


def _fact_line(t: TestFact) -> str:
    rel = t.relation.qualified
    cols = ", ".join(_unquote(c) for c in t.columns)
    if t.fact == KEY:
        what = f"{rel}: {cols}"
    elif t.fact == NOT_NULL:
        what = f"{rel}.{cols}"
    elif t.fact == LINK:
        what = f"{rel}.{cols} -> {t.to.qualified}.{', '.join(map(_unquote, t.to_columns))}"
    else:
        shown = ", ".join(_quoted(v) for v in t.values[:20])
        more = f" and {len(t.values) - 20} more" if len(t.values) > 20 else ""
        what = f"{rel}.{cols}: {shown or '(none)'}{more}"
    return f"- {what}  ({_test_label(t)})"


def _unused_line(t: TestFact) -> str:
    on = f" on {t.relation.qualified}" if t.relation is not None else ""
    detail = f" ({t.detail})" if t.detail else ""
    return f"- {_test_label(t)}{on}: {t.reason}{detail}"


def lines(m: Manifest, shown: str) -> list[str]:
    c = m.counts()
    project = f", project {m.project}" if m.project else ""
    out = [f"truequery dbt facts: {shown} (manifest v{m.version}, dbt "
           f"{m.dbt_version}{project})",
           f"{c['tests']:,} test{'s' if c['tests'] != 1 else ''}: {c['mapped']:,} "
           f"mapped to a declared fact, {c['unused']:,} unused. Unit tests: "
           f"{c['unit_tests']:,} (they check a model's logic on rows written in "
           "YAML, not the data, so they give no fact).", DECLARED_LINE]
    for kind, title in _TITLES:
        found = sorted(m.mapped(kind), key=lambda t: (t.relation.qualified, t.columns,
                                                      t.unique_id))
        if found:
            out += ["", f"{title} ({len(found):,})", *map(_fact_line, found)]
    unused = sorted(m.unused(), key=lambda t: (REASONS.index(t.reason), t.unique_id))
    if unused:
        out += ["", f"Unused ({len(unused):,}): tests TrueQuery takes no fact from",
                *map(_unused_line, unused)]
    return out


def as_json(m: Manifest, shown: str, warnings: list[str]) -> dict:
    return {"manifest": shown, "manifest_version": m.version,
            "dbt_version": m.dbt_version, "project": m.project,
            "warnings": warnings, "counts": m.counts(),
            "tests": [t.as_dict() for t in m.tests],
            "unit_tests": [{"unique_id": u, "status": "unused", "reason": UNIT_TEST}
                           for u in m.unit_tests]}
