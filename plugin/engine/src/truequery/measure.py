"""`truequery init --from-db NAME --measure`: facts about a database from
its rows, into the facts store (`facts.py`).

Per table: rows, NULLs, distinct values, short value lists, smallest and
largest, and which columns (or pairs) are unique. Between tables: links,
how many rows each side has per value, and near-copies
(`measurelinks.py`). The SQL is in `measuresql.py`.

The same data gives the same file: the work goes in a fixed order, tables
with few rows first, and stops at a budget counted in queries and rows,
never at a time of day. What it didn't reach is listed as not checked.
Only a query's own time limit can differ between two runs; it is recorded
as "timed out". Each finished table is saved, so a build that was stopped
goes on where it was. A later run counts every table's rows and measures
again only the tables whose count, columns or keys changed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal

from truequery import facts as F
from truequery import initfrom as IF
from truequery import project as P
from truequery.adapters import errors
from truequery.measuresql import DATE, DIALECTS, NUMBER, OTHER, TEXT
from truequery.resultcheck import MAX_TIMEOUT_MS

# The budget: an overnight build at most, at the one to five million rows a
# second a database reads for such queries. Tables may use this share of
# it, so a schema of huge tables still gets some links.
MAX_QUERIES = 50_000
MAX_ROWS = 10_000_000_000
TABLE_SHARE = 0.6
TIMEOUT_MS = MAX_TIMEOUT_MS       # per query: the adapters' own limit
GIVE_UP_AFTER = 3                 # timeouts in one table, then its rest is skipped

BATCH_COLUMNS = 20                # columns per scan, at most
BATCH_ROWS = 2_000_000            # fewer columns per scan on larger tables
MIN_KEY_ROWS = 20                 # fewer rows can be unique by accident
MAX_KEY_LENGTH = 100              # a longer text is prose, not a key
MAX_PAIR_TRIES = 15               # pairs tried as a two-column key, per table
MAX_PAIR_KEYS = 3                 # found, then no more are tried
MIN_REPEATS = 3                   # repeats expected if a pair were unrelated

FORMAT = 1                        # change it to measure everything again

ID_WORDS = frozenset({"id", "ids", "key", "code", "no", "nr", "num", "number",
                      "uuid", "guid", "ref", "reference", "identifier", "ident",
                      "pk", "fk", "sk"})
ID_ENDS = ("id", "key", "ref")    # also run together: `customerid`


class Stopped(Exception):
    """The build can't go on; what is finished is kept. Safe to show."""


class _Failed(Exception):
    def __init__(self, reason: str, code: str | None = None) -> None:
        super().__init__(reason)
        self.why = {"reason": reason, **({"code": code} if code else {})}


class Reader:
    """One query at a time through the adapter (its gate, its read-only
    transaction, its timeouts). Opens the connection again when a query
    broke it. `spent` is the budget's count, `ran` what this run did."""

    def __init__(self, connect) -> None:
        self._connect = connect
        self.adapter = connect()
        self.spent = {"queries": 0, "rows": 0}
        self.ran = {"queries": 0, "rows": 0}
        self.share = 1.0

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.adapter.close()

    def afford(self, rows: int, queries: int = 1) -> bool:
        return (self.spent["queries"] + queries <= MAX_QUERIES * self.share
                and self.spent["rows"] + rows <= MAX_ROWS * self.share)

    def charge(self, rows: int, queries: int = 1) -> None:
        self.spent["queries"] += queries
        self.spent["rows"] += rows

    def rows(self, sql: str, cost: int, *, max_rows: int = 1,
             charge: bool = True) -> tuple:
        """The query's rows; `cost` is how many rows of tables it reads."""
        if charge:
            if not self.afford(cost):
                raise _Failed("budget")
            self.charge(cost)
        self.ran["queries"] += 1
        self.ran["rows"] += cost
        for again in (True, False):
            try:
                return self.adapter.execute_readonly(
                    sql, max_rows=max_rows, timeout_ms=TIMEOUT_MS).rows
            except errors.QueryTimeout as exc:
                raise _Failed("timed out", exc.code) from None
            except errors.QueryFailed as exc:
                raise _Failed("query failed", exc.code) from None
            except errors.QueryRefused:
                raise _Failed("query failed", "GATE") from None
            except errors.AdapterError as exc:
                # The connection is gone (a stopped query can close it).
                self.close()
                if not again:
                    raise Stopped(str(exc)) from None
                try:
                    self.adapter = self._connect()
                except errors.AdapterError as exc2:
                    raise Stopped(str(exc2)) from None

    def one(self, sql: str, cost: int, *, charge: bool = True) -> tuple:
        return self.rows(sql, cost, charge=charge)[0]


@dataclass(eq=False)
class Table:
    """A table of the catalog, with what was measured so far."""
    meta: object
    bare: str                         # its name without the schema
    sql_name: str
    is_view: bool
    digest: str
    entry: dict                       # its entry in facts.json
    families: dict[str, str]
    missed: list[dict] = field(default_factory=list)   # not_checked entries

    @property
    def name(self) -> str:
        return self.meta.relation

    @property
    def spelled(self) -> set[str]:
        """How `--tables` can name it, lower case."""
        return {self.name.lower(), self.bare.lower()}

    @property
    def rows(self) -> int | None:
        return (self.entry.get("measured") or {}).get("rows")

    @property
    def declared_keys(self) -> list[list[str]]:
        return self.entry["declared"]["keys"]


# -- names -----------------------------------------------------------------------

def words(name: str) -> list[str]:
    """The name's words, lower case, singular: `OrderItems` and
    `order_items` both give order, item, and `SKUCode` gives sku, code."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    spaced = re.sub(r"([A-Z])([A-Z][a-z])", r"\1 \2", spaced)
    return [_singular(w) for w in re.findall(r"[^\W_]+", spaced.lower())]


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "xes", "ches", "shes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def idish(name: str) -> bool:
    parts = words(name)
    return bool(ID_WORDS & set(parts)) or bool(parts) and (
        len(parts[-1]) >= 5 and parts[-1].endswith(ID_ENDS))


# -- one table ---------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:32]


_DATE_TEXT = re.compile(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,9})?)?"
                        r"(?:Z|[+-]\d\d:?\d\d)?)?")


def _plain(value):
    """A cell as JSON can hold it; None when it can't be one of ours."""
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat(" ") if isinstance(value, datetime) else value.isoformat()
    return None if isinstance(value, (bytes, bytearray)) else str(value)


def _edge(value):
    """A smallest or largest: numbers and dates only, whatever the column's
    declared type (SQLite keeps any text in any column)."""
    plain = _plain(value)
    if isinstance(plain, str) and not isinstance(value, (Decimal, float)) \
            and not _DATE_TEXT.fullmatch(plain):
        return None
    return plain


# Secrets get the same treatment as personal data.
_SECRET_WORDS = frozenset({"password", "passwd", "pwd", "passphrase", "passcode",
                           "secret", "token", "credential", "salt", "otp", "pin",
                           "cvv", "cvc", "apikey"})
_SECRET_KEYS = frozenset({"api", "private", "access", "auth", "encryption",
                          "signing"})
_SECRET_VALUE = re.compile(
    r"(?:sk|pk|rk)[-_](?:live|test|proj|ant)[-_]\w|gh[pousr]_\w|github_pat_|xox[a-z]-|AKIA\w|AIza\w|"
    r"eyJ[\w-]+\.|glpat-|-----BEGIN |\w+://[^/\s:@]*:[^@\s]+@|\$2[aby]\$")


def personal_by_name(column) -> str | None:
    parts = words(column.name)
    secret = _SECRET_WORDS & set(parts) or (
        "key" in parts and _SECRET_KEYS & set(parts))
    return "by its name" if secret or IF.is_pii_name(column.name) else \
        IF.personal_data_reason(column.name, "string", [])


def _personal_by_values(column, values: list) -> str | None:
    texts = [v for v in values if isinstance(v, str)]
    # One email address among status words is one too many.
    if any(IF._EMAIL_RE.match(v.strip()) for v in texts):
        return "its values look like email addresses"
    if any(_SECRET_VALUE.match(v.strip()) for v in texts):
        return "its values look like passwords or keys"
    return IF.personal_data_reason(column.name, "string", texts)


def _native(column) -> str:
    """The declared type without an ENUM's or SET's list: those are values."""
    text = column.native_type
    return text.split("(", 1)[0] if text.lower().startswith(("enum", "set")) else text


def declared_entry(meta, is_view: bool) -> dict:
    keys = [list(k) for k in ((meta.primary_key,) if meta.primary_key else ())]
    keys += [list(k) for k in meta.unique_keys if list(k) not in keys]
    return {"type": "view" if is_view else "table", "declared": {
        "columns": {c.name: {"type": c.logical_type, "native": _native(c),
                             "nullable": c.nullable} for c in meta.columns},
        "keys": keys}}


def measure_table(t: Table, rows: int, reader: Reader, sql, values: bool,
                  private: set[str]) -> None:
    """Fill `t.entry["measured"]`. `private`: columns a contract marks
    `pii: true` (lower case)."""
    before = dict(reader.spent)
    columns: dict[str, dict] = {}
    measured = {"at": _now(), "rows": rows, "all_rows": True, "columns": columns,
                "keys": []}
    t.entry["measured"] = measured
    by_name = {c.name: c for c in t.meta.columns}
    if rows:
        _column_facts(t, rows, reader, sql, columns)
        timeouts = 0
        for name, col in columns.items():
            why = personal_by_name(by_name[name]) or (
                "pii: true in a contract" if name.lower() in private else None)
            if why:
                col["personal"] = why
                _drop_values(col)
            if not values:
                _drop_values(col)
                continue
            if why or t.families[name] == OTHER or \
                    not 0 < col.get("distinct", 0) <= F.MAX_VALUES:
                continue
            try:
                if timeouts >= GIVE_UP_AFTER:
                    raise _Failed("timed out")
                got = reader.rows(sql.values(t.sql_name, name, t.families[name]),
                                  rows, max_rows=F.MAX_VALUES + 1)
            except _Failed as exc:
                timeouts += exc.why["reason"] == "timed out"
                t.missed.append({"what": "columns", "table": t.name,
                                 "columns": [name], **exc.why})
                continue
            _keep_values(col, by_name[name], [r[0] for r in got])
        measured["keys"] = _keys(t, rows, reader, sql, columns)
    t.entry["read"] = {k: reader.spent[k] - before[k] for k in before}


def _drop_values(col: dict) -> None:
    for name in F.VALUE_FIELDS:
        col.pop(name, None)


def _keep_values(col: dict, column, cells: list) -> None:
    listed = [_plain(v) for v in cells]
    if len(listed) != col["distinct"] or any(v is None for v in listed):
        return   # the table changed meanwhile, or bytes: no list
    why = _personal_by_values(column, listed)
    if why:
        col["personal"] = why
        _drop_values(col)
        return
    cut = [v for v in listed if isinstance(v, str) and len(v) > F.MAX_VALUE_CHARS]
    if len(set(listed)) < len(listed) - len(cut):
        return   # cut at a NUL character: two values would read as one
    col["values"] = [v[:F.MAX_VALUE_CHARS] if isinstance(v, str) else v
                     for v in listed]
    if cut:
        col["values_cut"] = len(cut)


def _column_facts(t: Table, rows: int, reader: Reader, sql, columns: dict) -> None:
    cols = [(c.name, t.families[c.name]) for c in t.meta.columns]
    size = max(1, min(BATCH_COLUMNS, BATCH_ROWS // rows))
    timeouts = 0
    for at in range(0, len(cols), size):
        batch = cols[at:at + size]
        todo = [batch]
        while todo:
            part = todo.pop(0)
            try:
                if timeouts >= GIVE_UP_AFTER:
                    raise _Failed("timed out")
                cells = reader.one(sql.column_facts(t.sql_name, part), rows)
            except _Failed as exc:
                timeouts += exc.why["reason"] == "timed out"
                if len(part) > 1 and exc.why["reason"] != "budget" \
                        and timeouts < GIVE_UP_AFTER:
                    todo = [[c] for c in part] + todo   # one bad column
                    continue
                for name, _family in part:
                    columns[name] = {"not_measured": exc.why}
                continue
            _read_column_facts(part, list(cells), columns)


def _read_column_facts(part, cells: list, columns: dict) -> None:
    total = cells.pop(0)
    for name, family in part:
        col = columns[name] = {"nulls": total - cells.pop(0)}
        if family == OTHER:
            continue
        col["distinct"] = cells.pop(0)
        if family == TEXT:
            longest, not_digits = cells.pop(0), cells.pop(0)
            col["max_length"] = int(longest or 0)
            col["digits"] = bool(col["distinct"]) and not not_digits
        else:
            for which in ("min", "max"):
                edge = _edge(cells.pop(0))
                if edge is not None:
                    col[which] = edge
        if family == NUMBER:
            col["whole"] = bool(col["distinct"]) and not cells.pop(0)


def joinable(family: str, col: dict) -> bool:
    """Whether a column could be a key or point at one."""
    if not col.get("distinct"):
        return False
    return (family == NUMBER and col["whole"]) or family == DATE or (
        family == TEXT and 0 < col["max_length"] <= MAX_KEY_LENGTH)


def _keys(t: Table, rows: int, reader: Reader, sql, columns: dict) -> list:
    """Unique columns, likeliest key first; else, with no key declared,
    unique pairs. Only minimal keys: a pair is tried only when no column
    is unique alone."""
    if rows < MIN_KEY_ROWS:
        return []
    order = {c.name: i for i, c in enumerate(t.meta.columns)}
    full = [n for n, c in columns.items()
            if c.get("nulls") == 0 and joinable(t.families[n], c)]
    single = [n for n in full if columns[n]["distinct"] == rows]
    if single:
        single.sort(key=lambda n: (t.families[n] == DATE, not idish(n), order[n]))
        return [[n] for n in single]
    if t.declared_keys:
        return []
    # Two columns with many values each are unique together by accident. A
    # pair counts only when unrelated columns would have repeated: with
    # d1 x d2 combinations, about rows^2 / (2 d1 d2) repeats.
    pairs = []
    for i, a in enumerate(full):
        for b in full[i + 1:]:
            room = columns[a]["distinct"] * columns[b]["distinct"]
            if min(columns[a]["distinct"], columns[b]["distinct"]) > 1 and \
                    rows <= room <= rows * rows / (2 * MIN_REPEATS):
                pairs.append((-(idish(a) + idish(b)), room, order[a], order[b], a, b))
    pairs.sort()
    found: list[list[str]] = []
    for n, (*_rank, a, b) in enumerate(pairs):
        if len(found) >= MAX_PAIR_KEYS:
            break
        try:
            if n >= MAX_PAIR_TRIES:
                raise _Failed("too many")
            if reader.one(sql.distinct_rows(t.sql_name, [a, b]), rows)[0] == rows:
                found.append([a, b])
        except _Failed as exc:
            t.missed.append({"what": "two-column keys", "table": t.name,
                             "count": len(pairs) - n, **exc.why})
            break
    return found


# -- the build -----------------------------------------------------------------------

_TABLE_WHATS = ("columns", "two-column keys")


@dataclass
class Result:
    doc: dict
    path: str
    ran: dict
    seconds: float
    reused: int                  # tables taken from an earlier run
    changed: int                 # measured again: their rows changed
    unchanged: bool              # nothing had to be measured


def private_columns(root: str, connection: str) -> dict[str, set[str]]:
    """{table name, lower case: columns} a contract marks `pii: true`, for
    this connection or none. A contract that can't be read could have
    marked any column, so it stops the build."""
    contracts, problems = P.load_contracts_reporting(root)
    if problems:
        raise F.FactsError(
            "a contract can't be read, so TrueQuery can't tell which columns "
            f"it marks pii: true; nothing was measured: {problems[0]}")
    out: dict[str, set[str]] = {}
    for contract in contracts.values():
        loc = contract.get("location") if isinstance(contract.get("location"), dict) else {}
        if loc.get("connection") not in (None, connection):
            continue
        marked = {str(n).lower() for n, spec in (contract.get("columns") or {}).items()
                  if isinstance(spec, dict) and spec.get("pii")}
        pii = contract.get("pii")   # version 1: a list of columns
        marked |= {str(n).lower() for n in pii} if isinstance(pii, list) else set()
        for name in (loc.get("relation"), contract.get("dataset"), contract.get("table")):
            if name:
                out.setdefault(str(name).split(".")[-1].lower(), set()).update(marked)
    return out


def _marked(before, private: dict[str, set[str]]) -> dict[str, set[str]]:
    """`private` and every column marked in an earlier build: another
    project on this database, whose contracts don't mark them, must not
    bring their values back. `facts forget` clears the marks."""
    out = {k: set(v) for k, v in private.items()}
    if isinstance(before, dict):
        for table, cols in before.items():
            if isinstance(cols, list):
                out.setdefault(table, set()).update(map(str, cols))
    return out


def _tables(metas, details, sql, schema: str) -> list[Table]:
    out = []
    for meta in sorted(metas, key=lambda m: m.relation):
        is_view = meta.relation in details.views
        entry = declared_entry(meta, is_view)
        fks = [[list(k.columns), k.to_relation, list(k.to_columns)]
               for k in details.foreign_keys if k.relation == meta.relation]
        # relation is schema.table; either may hold a dot
        bare = meta.relation[len(schema) + 1:]
        out.append(Table(
            meta=meta, bare=bare, is_view=is_view, entry=entry,
            sql_name=f"{sql.ident(schema)}.{sql.ident(bare)}",
            families={c.name: sql.family(c) for c in meta.columns},
            digest=_digest([FORMAT, MAX_QUERIES, MAX_ROWS, meta.relation,
                            entry, fks])))
    return out


def _names(tables: list[Table], database: str) -> set[str]:
    names = {database}
    for t in tables:
        names.add(t.name)
        for c in t.meta.columns:
            names |= {c.name, c.logical_type, _native(c)}
    return names


def build(target: F.Target, connect, *, wanted: list[str] | None = None,
          values: bool | None = None, fresh: bool = False,
          private: dict[str, set[str]] | None = None, say=lambda line: None
          ) -> Result:
    """Measure and store. `connect()` opens the adapter; `wanted` are the
    `--tables` (None: all); `say` gets one line per table."""
    store = F.Store(target.id)
    with store.lock():
        store.remove_leftovers()
        keep, note = F.choose_values(store.meta(), values)
        if note:
            say(note)
        if not keep and store.drop_values():
            say("removed the values stored before")
        store.set_meta(kind=target.kind, database=target.database, values=keep,
                       connection_id=target.connection_id)
        if fresh:
            store.remove(F.PROGRESS)
            # Kept, so a stopped --fresh build doesn't go on from the old
            # facts of these tables.
            store.set_meta(fresh=["*"] if wanted is None else
                           sorted(w.lower() for w in wanted))
        started = time.monotonic()
        reader = Reader(connect)
        try:
            return _build(store, target, reader, wanted, keep, private or {},
                          say, started)
        finally:
            reader.close()


def _build(store, target, reader, wanted, values, private, say, started):
    from truequery import __version__, measurelinks
    sql = DIALECTS[target.kind]()
    adapter = reader.adapter
    metas = adapter.introspect_schema(schema=target.database)
    details = adapter.catalog_details(schema=target.database)
    tables = _tables(metas, details, sql, target.database)
    names = _names(tables, target.database)
    private = _marked(store.meta().get("marked"), private)
    store.set_meta(tables=sum(not t.is_view for t in tables),
                   marked={k: sorted(v) for k, v in sorted(private.items()) if v})
    asked = None if wanted is None else {w.lower() for w in wanted}
    redo = set(store.meta().get("fresh") or ())
    old, pieces, began = store.facts(), store.pieces(), _now()
    reused = _reuse(tables, pieces, old, values, private, lambda t: bool(
        redo & {"*", *t.spelled}) and (asked is None or bool(asked & t.spelled)))

    # Rows first: tables with few rows go first, so a budget that runs out
    # has covered the most tables.
    counted, changed = [], 0
    for t in tables:
        if t.is_view:
            continue
        if asked is not None and not asked & t.spelled:
            if t.rows is None:
                t.entry["not_measured"] = {"reason": "not asked for"}
        elif not t.meta.columns:
            t.entry["not_measured"] = {"reason": "no readable columns"}
        else:
            try:
                rows = reader.one(sql.count(t.sql_name), 0, charge=False)[0]
            except _Failed as exc:
                if t not in reused:     # else its earlier facts stay
                    t.entry["not_measured"] = exc.why
                continue
            reader.ran["rows"] += rows
            if t in reused:
                if rows == t.rows:
                    continue
                reused.remove(t)
                t.entry, t.missed, changed = declared_entry(t.meta, False), [], changed + 1
                say(f"{F.shown(t.name)}: the number of rows changed, so it is "
                    "measured again")
            counted.append((rows, t))
    # What finished tables cost counts too, so a build that was stopped ends
    # at the same point as one that wasn't. Counting the rows is free: it
    # decides the order.
    for t in reused:
        reader.charge(t.entry["read"]["rows"], t.entry["read"]["queries"])
    reader.share = TABLE_SHARE
    counted.sort(key=lambda pair: (pair[0], pair[1].name))
    for n, (rows, t) in enumerate(counted, 1):
        if not reader.afford(rows):
            t.entry["not_measured"] = {"reason": "budget"}
            say(f"[{n}/{len(counted)}] {F.shown(t.name)}: not measured (budget)")
            continue
        measure_table(t, rows, reader, sql, values,
                      private.get(t.bare.lower(), set()))
        store.add_piece({"piece": "table", "digest": t.digest, "name": t.name,
                         "values": values, "table": t.entry,
                         "not_checked": t.missed}, names)
        keys = len(t.entry["measured"]["keys"])
        say(f"[{n}/{len(counted)}] {F.shown(t.name)}: {rows:,} rows, "
            f"{F._plural(len(t.meta.columns), 'column')}"
            + (f", {F._plural(keys, 'measured key')}" if keys else ""))
    reader.share = 1.0

    links = measurelinks.build(tables, details.foreign_keys, reader, sql, store,
                               names, target.database, pieces,
                               {} if redo else old, say)
    doc = {
        "version": F.VERSION, "truequery": __version__, "kind": target.kind,
        "database": target.database, "started": began, "finished": _now(),
        "values": values, "tables": {t.name: t.entry for t in tables},
        "links": links.links, "groups": links.groups,
        "cant_tell": links.cant_tell, "cant_tell_more": links.cant_tell_more,
        "near_copies": links.near_copies,
        "not_checked": [m for t in tables for m in t.missed] + links.missed,
        "read": dict(reader.spent), "links_digest": links.digest,
        "digests": {t.name: t.digest for t in tables if t.rows is not None},
    }
    unchanged = not counted and links.reused
    if unchanged and old:
        doc["started"], doc["finished"] = old["started"], old["finished"]
    store.write_facts(doc, names)
    store.remove(F.PROGRESS)
    store.set_meta(fresh=[])
    return Result(doc=doc, path=store.path(F.FACTS), ran=dict(reader.ran),
                  seconds=time.monotonic() - started, reused=len(reused),
                  changed=changed, unchanged=unchanged)


def _reuse(tables, pieces, old, values, private, redo) -> list[Table]:
    """Take finished tables from a stopped build, then from the last
    facts file (not one to `redo`: --fresh). Not when the columns, the keys or the limits changed, nor
    for a table measured without values when they are wanted."""
    done: dict[str, tuple] = {}
    for name, digest in (old.get("digests") or {}).items():
        if name in old["tables"]:
            done[name] = (digest, old["values"], old["tables"][name],
                          [m for m in old["not_checked"]
                           if m["what"] in _TABLE_WHATS and m.get("table") == name])
    saved = set()
    for p in pieces:
        if p["piece"] == "table":
            saved.add(p["name"])
            done[p["name"]] = (p["digest"], p["values"], p["table"],
                               p.get("not_checked") or [])
    out = []
    for t in tables:
        digest, had_values, entry, missed = done.get(t.name, (None,) * 4)
        if t.name not in saved and redo(t):
            continue
        if digest != t.digest or "measured" not in (entry or {}) or \
                (values and not had_values):
            continue
        t.entry, t.missed = entry, missed
        out.append(t)
        # A contract may have marked a column since.
        marked = private.get(t.bare.lower(), set())
        for name, col in entry["measured"]["columns"].items():
            if name.lower() in marked:
                col.setdefault("personal", "pii: true in a contract")
                _drop_values(col)
    return out


def summary(result: Result) -> dict:
    """Counts and places, no values and no names from the data."""
    doc = result.doc
    entries = list(doc["tables"].values())
    measured = [e for e in entries if "measured" in e]
    keys = [e for e in measured if e["measured"]["keys"] and not e["declared"]["keys"]]
    skipped = [e["not_measured"]["reason"] for e in entries if "not_measured" in e]
    return {
        "tables": len(measured), "views": sum(e["type"] == "view" for e in entries),
        "empty_tables": sum(not e["measured"]["rows"] for e in measured),
        "tables_with_a_declared_key": sum(bool(e["declared"]["keys"]) for e in measured),
        "tables_with_a_measured_key": len(keys),
        "links": len(doc["links"]),
        "links_declared": sum(x["source"] == "declared" for x in doc["links"]),
        "groups": len(doc["groups"]),
        "cant_tell": len(doc["cant_tell"]) + doc["cant_tell_more"],
        "near_copies": len(doc["near_copies"]),
        "tables_not_measured": {r: skipped.count(r) for r in sorted(set(skipped))},
        "not_checked": sum(m.get("count", 1) for m in doc["not_checked"]),
        "values_stored": doc["values"],
        "seconds": round(result.seconds, 1), "queries": result.ran["queries"],
        "rows_read": result.ran["rows"], "tables_reused": result.reused,
        "tables_changed": result.changed,
        "file": result.path,
    }


def summary_lines(name: str, result: Result) -> list[str]:
    s = summary(result)
    n = F._plural
    lines = [f"measured {name}: {n(s['tables'], 'table')}"
             + (f" ({s['empty_tables']:,} empty)" if s["empty_tables"] else "")
             + (f", {n(s['views'], 'view')} (columns only)" if s["views"] else "")]
    lines.append(f"  keys         {n(s['tables_with_a_declared_key'], 'table')} with "
                 f"a declared key, {s['tables_with_a_measured_key']:,} more with a "
                 "measured one")
    lines.append(f"  links        {s['links']:,} ({s['links_declared']:,} declared, "
                 f"{s['links'] - s['links_declared']:,} measured)")
    if s["groups"]:
        lines.append(f"  same values  {n(s['groups'], 'group')} of columns "
                     "holding the same values (any two join)")
    if s["cant_tell"]:
        lines.append(f"  can't tell   {n(s['cant_tell'], 'number column')} may point "
                     "at a key that counts 1, 2, 3, but only the values say so "
                     "(listed in the file)")
    lines.append(f"  near-copies  {n(s['near_copies'], 'pair')} of tables")
    missed = [f"{n(c, 'table')} ({r})" for r, c in s["tables_not_measured"].items()]
    if s["not_checked"]:
        missed.append(f"{s['not_checked']:,} smaller things (listed in the file)")
    lines.append(f"  not checked  {', '.join(missed) if missed else 'nothing left out'}")
    lines.append(
        f"  read         only the row counts: they and the columns are the same "
        f"as in the build of {result.doc['finished']} (--fresh measures again)"
        if result.unchanged else
        f"  read         {s['queries']:,} queries, {s['rows_read']:,} rows, "
        f"{s['seconds']:,} s" + (f"; {n(s['tables_reused'], 'table')} kept from "
                                 "an earlier run" if s["tables_reused"] else "")
        + (f"; {n(s['tables_changed'], 'table')} measured again (rows changed)"
           if s["tables_changed"] else ""))
    lines.append("  values       " + (
        "short lists of values, smallest and largest are in the file "
        "(--no-values leaves them out)" if s["values_stored"] else
        "none in the file (--no-values)"))
    lines.append(f"  file         {s['file']}")
    lines.append(f"  remove it    truequery facts forget --connection {name}")
    return lines
