"""Contracts and a database catalog: `truequery init --from-db` drafts
contracts from it, and `truequery verify --schema` shows where the two
disagree.

Both read the catalog only (`TableMeta` from the adapter's
`introspect_schema`): no table is scanned and no value is read. With
`init --from-db --measure` the caller also passes the keys `measure.py`
found, and a draft asks about them: names and counts only. Nothing here
runs in a hook, and the adapters are imported only by the caller.
"""

from __future__ import annotations

import os
import re

import yaml

from truequery import contract_v2 as C2
from truequery import facts as F
from truequery import initfrom as IF
from truequery import project as P
from truequery import safewrite
from truequery import projectread as PR

HEADER = [
    "A draft written by `truequery init --from-db` from the database's",
    "catalog (column types, NOT NULL, primary and unique keys); no rows",
    "were read and nobody has confirmed it yet. The TODO lines are the",
    "questions: answer them in the /truequery init interview (or edit this",
    "file), then remove `status: draft` from what you confirmed.",
]
MEASURED_HEADER = [
    "A draft written by `truequery init --from-db --measure` from the",
    "database's catalog (column types, NOT NULL, primary and unique keys)",
    "and from counting its rows. No value from the data is in it, and",
    "nobody has confirmed it yet. The TODO lines are the",
    *HEADER[3:],
]


def _key_entry(cols: tuple[str, ...]):
    return list(cols) if len(cols) > 1 else cols[0]


def _render(contract: dict, comments: dict, header=HEADER) -> str:
    lines = [f"# {h}" for h in header]
    s, c = IF._s, IF._comment
    for key in ("version", "dataset", "status", "inferred_from", "kind"):
        lines.append(f"{key}: {s(contract[key])}")
    lines.append("location:")
    for key in ("connection", "relation"):
        lines.append(f"  {key}: {s(contract['location'][key])}")
    lines.append(f"grain: {s(contract['grain'])}")
    keys = ", ".join(IF._flow_list(k) if isinstance(k, list) else s(k)
                     for k in contract["keys"])
    lines.append(f"keys: [{keys}]")
    lines.append("columns:")
    for name, spec in contract["columns"].items():
        lines.append(f"  {s(name)}:")
        for key in ("type", "nullable", "time_zone", "pii", "status"):
            if key in spec:
                lines.append(f"    {key}: {s(spec[key])}"
                             + c(comments.get((name, key), "")))
    return "\n".join(lines) + "\n"


def _draft(table, connection: str, dataset: str, measured: dict | None = None
           ) -> dict:
    """`measured`: {"rows": n, "keys": [[column, …], …]} when the table's
    rows were counted."""
    columns: dict[str, dict] = {}
    comments: dict = {}
    questions: list[str] = []
    for col in table.columns:
        spec: dict = {"type": col.logical_type, "nullable": col.nullable}
        if col.logical_type == "timestamp":
            if col.time_zone == "UTC":
                spec["time_zone"] = "UTC"
            else:
                spec["time_zone"] = "naive"
                spec["status"] = "draft"
                zone = ("" if "without time zone" in col.native_type
                        else " (no zone)")
                q = (f"the column is {col.native_type}{zone}: are these "
                     "UTC, or local time somewhere (which zone)?")
                comments[(col.name, "status")] = f"TODO: {q}"
                questions.append(f"{col.name}: {q}")
        if IF.is_pii_name(col.name):
            spec["pii"] = True
            spec["status"] = "draft"
            q = ("looks like personal data (by its name): keep pii: true? "
                 "Its values are never listed")
            comments[(col.name, "status")] = f"TODO: {q}"
            questions.append(f"{col.name}: {q}")
        columns[col.name] = spec
    keys = []
    if table.primary_key:
        keys.append(_key_entry(table.primary_key))
    for uk in table.unique_keys:
        entry = _key_entry(uk)
        if entry not in keys:
            keys.append(entry)
    if table.primary_key:
        grain = (f"TODO: one row per {', '.join(table.primary_key)}? The "
                 "database enforces it as the primary key")
    elif table.unique_keys:
        grain = (f"TODO: one row per {', '.join(table.unique_keys[0])}? The "
                 "database enforces it as a unique key (no primary key)")
    elif measured and measured["keys"]:
        grain = (f"TODO: one row per {', '.join(measured['keys'][0])}? "
                 f"measured: unique over {measured['rows']:,} rows (the "
                 "database doesn't enforce it)")
        if measured["keys"][1:]:
            grain += "; also unique: " + "; ".join(
                " + ".join(k) for k in measured["keys"][1:3])
    else:
        grain = ("TODO: the database enforces no primary or unique key: what "
                 "is one row?")
    ask = grain[len("TODO: "):]
    questions.insert(0, f"grain: {ask}" + (
        "" if ask.endswith("?") else ". Confirm the grain and the key"))
    contract = {
        "version": 2, "dataset": dataset, "status": "draft",
        "inferred_from": (f"truequery init --from-db: the catalog of "
                          f"connection {connection}, table {table.relation}; "
                          + ("its rows were counted" if measured else
                             "no rows read")),
        "kind": "table",
        "location": {"connection": connection, "relation": table.relation},
        "grain": grain, "keys": keys, "columns": columns,
    }
    return {"contract": contract, "comments": comments, "questions": questions}


def no_draft(table) -> str | None:
    """Why a contract can't hold this table, by its names, or None."""
    if not C2.is_valid_dotted_ident(table.relation):
        return "a contract can't name this table"
    bad = [c.name for c in table.columns if not C2.is_valid_ident(c.name)]
    if bad:
        return f"a contract can't hold the column name {bad[0]!r}" + (
            f" (and {len(bad) - 1:,} more)" if bad[1:] else "")
    return None


def _described(root: str, connection: str) -> tuple[dict, dict]:
    """({dataset: file}, {table of `connection`: file}), lower case, from
    every contract file: one that isn't valid describes its table too. A
    contract for a file only takes its dataset's name."""
    datasets, tables = {}, {}
    cdir = os.path.join(root, "contracts")
    for name in sorted(os.listdir(cdir)) if os.path.isdir(cdir) else ():
        stem, ext = os.path.splitext(name)
        if ext.lower() not in (".yaml", ".yml"):
            continue
        try:
            with PR.open_text(os.path.join(cdir, name),
                              errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        try:
            raw = yaml.safe_load(text)
        except (yaml.YAMLError, ValueError):       # ValueError: 2024-02-30
            # The first of each: a note further down can name another table.
            found = dict(reversed(_NAMES.findall(text)))
            raw = {**found, "location": found}
        if not isinstance(raw, dict):
            continue
        loc = raw.get("location") if isinstance(raw.get("location"), dict) else {}
        dataset = str(raw.get("dataset") or raw.get("table") or "").lower()
        datasets.setdefault(dataset, stem)
        if loc.get("connection") in (None, connection) and not loc.get("path"):
            tables.setdefault(str(loc.get("relation") or dataset).lower(), stem)
    return datasets, tables


# In a file that isn't YAML, a name is still on a line of its own.
_NAMES = re.compile(r"^\s*(dataset|table|connection|relation):\s*[\"']?([\w.$-]+)",
                    re.MULTILINE)


def plan(root: str, connection: str, tables: list,
         measured: dict | None = None) -> dict:
    """Drafts for `tables` (TableMeta), with the ones already covered by a
    contract or that can't be a file name set aside. `measured`:
    {relation: {"rows", "keys"}} from `init --measure`; then a table no
    contract can hold is set aside too, instead of stopping a run that may
    have taken hours."""
    config = P.load_config(root) or {}
    _valid, files, _locs = IF._existing(root)
    datasets, covered = _described(root, connection)
    by_name: dict[str, int] = {}
    for t in tables:
        name = t.relation.split(".")[-1].lower()
        by_name[name] = by_name.get(name, 0) + 1
    drafts, kept = [], []
    for t in tables:
        bare = t.relation.split(".")[-1]
        raw = bare if by_name[bare.lower()] == 1 else t.relation.replace(".", "_")
        dataset = IF._safe_name(raw)
        by = covered.get(t.relation.lower()) or covered.get(bare.lower())
        if by:
            kept.append({"table": t.relation, "reason": "already has a contract",
                         "contract": by})
            continue
        if dataset.lower() in datasets:
            kept.append({"table": t.relation, "contract": datasets[dataset.lower()],
                         "reason": "a contract for a dataset of that name exists"})
            continue
        if dataset.lower() in files:
            kept.append({"table": t.relation, "contract": dataset,
                         "reason": "a contract file with that name exists"})
            continue
        counted = (measured or {}).get(t.relation)
        why = None if measured is None else no_draft(t)
        if not why:
            try:
                entry = _checked_draft(t, connection, dataset, counted, config)
            except ValueError as exc:
                if measured is None:
                    raise
                why = str(exc)
        if why:
            kept.append({"table": t.relation, "contract": None,
                         "reason": f"no draft: {why}"})
            continue
        files.add(dataset.lower())
        drafts.append(entry)
    return {"connection": connection, "drafts": drafts, "kept": kept,
            "measured": measured is not None}


def _checked_draft(t, connection: str, dataset: str, counted, config: dict) -> dict:
    entry = _draft(t, connection, dataset, counted)
    entry.update(name=dataset, table=t.relation,
                 file=f"contracts/{dataset}.yaml",
                 columns=len(t.columns), counted=bool(counted))
    entry["text"] = text = _render(entry["contract"], entry["comments"],
                                   MEASURED_HEADER if counted else HEADER)
    if yaml.safe_load(text) != entry["contract"]:
        raise ValueError(f"internal error: the draft for {t.relation} "
                         "doesn't read back as written; nothing was written")
    C2.validate_contract_v2(entry["contract"], entry["file"])
    problems = C2.check_contract_connection(
        entry["contract"], config.get("connections") or {}, entry["file"])
    if problems:
        raise ValueError("; ".join(problems))
    return entry


def write(root: str, result: dict) -> list[str]:
    """Write the drafts through the safe-write helper; never over a file."""
    cdir = os.path.join(root, "contracts")
    targets = [cdir] + [os.path.join(root, e["file"]) for e in result["drafts"]]
    for path in targets:
        safewrite.check(root, path)
    safewrite.makedirs(root, cdir)
    written = []
    for entry in result["drafts"]:
        try:
            with safewrite.open_text(root, os.path.join(root, entry["file"]),
                                     "x", newline="\n") as handle:
                handle.write(entry["text"])
        except FileExistsError:
            continue
        written.append(entry["file"])
    return written


def render_text(result: dict, written: list[str]) -> list[str]:
    lines = []
    for e in result["drafts"]:
        if e["file"] in written:
            lines.append(f"wrote {e['file']} (draft): connection "
                         f"{result['connection']}, table {e['table']}, "
                         f"{IF._plural(e['columns'], 'column')}, "
                         + ("rows counted" if e["counted"] else "no rows read"))
        else:
            lines.append(f"kept existing {e['file']} (a draft for {e['table']} "
                         "wasn't written over it)")
    for k in result["kept"]:
        lines.append(f"kept: {k['table']}: {k['reason']}" + (
            f" (contracts/{k['contract']}.yaml)" if k["contract"] else ""))
    qs = [(e["name"], q) for e in result["drafts"] if e["file"] in written
          for q in e["questions"]]
    if qs:
        lines.append("Questions for the interview (/truequery init), or "
                     "answer them in the contracts:")
        for name, q in qs:
            lines.append(f"  {name}: {q}" if q.startswith("grain:")
                         else f"  {name}.{q}")
    lines.append(f"init --from-db: {IF._plural(len(written), 'draft contract')} "
                 f"written, {len(result['kept']) + len(result['drafts']) - len(written):,} "
                 "kept. Read: the catalog "
                 + ("and the rows, for counts (below)" if result["measured"]
                    else "only (no table was scanned)"))
    return [F.shown(line) for line in lines]


def public(result: dict, written: list[str]) -> dict:
    return {"connection": result["connection"],
            "drafts": [{"file": e["file"], "dataset": e["name"],
                        "table": e["table"], "questions": e["questions"],
                        "written": e["file"] in written}
                       for e in result["drafts"]],
            "kept": result["kept"]}


# -- verify --schema ----------------------------------------------------------

def _find(tables: list, relation: str):
    rel = relation.lower()
    exact = [t for t in tables if t.relation.lower() == rel]
    if exact:
        return exact[0]
    bare = [t for t in tables if t.relation.split(".")[-1].lower() == rel]
    return bare[0] if len(bare) == 1 else None


def _key_set(keys) -> list[tuple[str, ...]]:
    out = []
    for k in keys or []:
        cols = tuple(str(c).lower() for c in (k if isinstance(k, list) else [k]))
        if cols not in out:
            out.append(cols)
    return out


def _cols(cols) -> str:
    return "(" + ", ".join(cols) + ")"


def compare(contract: dict, table) -> list[str]:
    """Plain-words differences between one contract and its table."""
    if table is None:
        return ["the table isn't in the database (or this role can't read it)"]
    diffs = []
    declared = {str(k).lower(): (str(k), v if isinstance(v, dict) else {})
                for k, v in (contract.get("columns") or {}).items()}
    actual = {c.name.lower(): c for c in table.columns}
    for low, (name, _spec) in declared.items():
        if low not in actual:
            diffs.append(f"column {name} is in the contract but not in the table")
    for low, col in actual.items():
        if low not in declared:
            diffs.append(f"column {col.name} is in the table but not in the "
                         "contract")
    for low, (name, spec) in declared.items():
        col = actual.get(low)
        if col is None:
            continue
        want = spec.get("type")
        if want and want != col.logical_type:
            diffs.append(f"column {name}: the contract says {want}, the table "
                         f"has {col.native_type} ({col.logical_type})")
        tz = spec.get("time_zone")
        if col.logical_type == "timestamp" and tz:
            if tz == "UTC" and col.time_zone != "UTC":
                diffs.append(f"column {name}: the contract says UTC, the table "
                             f"has {col.native_type} (no zone)")
            elif tz != "UTC" and col.time_zone == "UTC":
                diffs.append(f"column {name}: the contract says {tz}, the "
                             f"table has {col.native_type} (stored as UTC)")
        nullable = spec.get("nullable")
        if nullable is False and col.nullable:
            diffs.append(f"column {name}: the contract says never empty, the "
                         "table allows NULL (no NOT NULL)")
        elif nullable is True and not col.nullable:
            diffs.append(f"column {name}: the contract allows empty values, "
                         "the table is NOT NULL")
    enforced = _key_set([list(table.primary_key)] if table.primary_key else [])
    enforced += [k for k in _key_set([list(u) for u in table.unique_keys])
                 if k not in enforced]
    wanted = _key_set(contract.get("keys"))
    for k in wanted:
        if k not in enforced:
            diffs.append(f"key {_cols(k)} is declared in the contract, but the "
                         "database doesn't enforce it (no primary key or "
                         "unique constraint on it)")
    for k in enforced:
        if k not in wanted:
            diffs.append(f"the database enforces the key {_cols(k)}, but the "
                         "contract doesn't declare it")
    return diffs


def schema_report(contracts: list[dict], tables_by_conn: dict) -> list[dict]:
    out = []
    for c in contracts:
        loc = c["location"]
        rel = str(loc.get("relation") or c.get("dataset"))
        table = _find(tables_by_conn[loc["connection"]], rel)
        out.append({"dataset": str(c.get("dataset")),
                    "connection": loc["connection"],
                    "table": table.relation if table else rel,
                    "differences": compare(c, table)})
    return out


def render_schema(report: list[dict], write_role: list[str],
                  more_than_read: tuple | list = ()) -> str:
    label = 13
    lines = ["TrueQuery schema check (the catalog against the contracts)"]
    for name in write_role:
        words = "can do more than read" if name in more_than_read else "can write"
        lines.append(f"{'Warning':<{label}}connection {name}: connected as a "
                     f"role that {words}; reads only, in a read-only "
                     "transaction (allowed by `allow_write_role` in your "
                     "own config)")
    for r in report:
        head = f"{r['dataset']} (connection {r['connection']}, table {r['table']})"
        if not r["differences"]:
            lines.append(f"{'Matches':<{label}}{head}")
            continue
        lines.append(f"{'Differs':<{label}}{head}:")
        for d in r["differences"]:
            lines.append(f"{'':<{label}}- {d}")
    n_diff = sum(len(r["differences"]) for r in report)
    n_tab = sum(1 for r in report if r["differences"])
    if not report:
        lines.append("no contract has a location.connection, so nothing was "
                     "compared")
    elif n_diff:
        lines.append(f"{n_tab:,} of {IF._plural(len(report), 'table')} differ "
                     f"from their contracts ({IF._plural(n_diff, 'difference')})"
                     ". Fix the contract or the table, then run "
                     "`truequery verify --schema` again")
    else:
        lines.append(f"{IF._plural(len(report), 'table')} compared, all match "
                     "their contracts. Read: the catalog only")
    return "\n".join(lines)
