"""`truequery facts search | table | path | name`, and the MCP tool
`truequery_facts`: what `init --from-db NAME --measure` found, asked one
question at a time.

Reads the facts file (`facts.py`) and which columns the project's contracts
mark `pii: true`, and nothing else: no database, no network, no model. It
never builds facts, never sees a query and never calls a fact confirmed.
The same question on the same file gives the same text.

Values from the data are printed on stdout only, between single quotes as
SQL writes them, with control characters escaped. Messages on stderr hold
names and counts.
"""

from __future__ import annotations

import difflib
import itertools
import math
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace

from truequery import facts as F
from truequery import project as P
from truequery.measure import ID_WORDS, idish, marked_by, words

PAGE_CHARS = 4_000       # an answer, its first and last line included
MAX_QUESTION = 500       # characters of a question that are read
VALUE_CHARS = 60         # of one value in a list
LIST_CHARS = 260         # of a list of values, in `table NAME`
BEST = 3                 # ways to join shown for two tables
MAX_STEPS = 3
MAX_TRIED = 20_000       # paths looked at, in a schema where all is linked
MAX_PATHS = 200          # equal paths listed, then counted
SAME_THINGS = 0.9        # of two keys' values in common, to be about the same things
MAX_FOUND = 25           # tables listed by a search, the best first
ALIKE = 4                # more tables put next to the first one alike


class Unanswered(Exception):
    """No answer, and why. No value in it. Exit 2."""


# -- text that is safe to print -----------------------------------------------------

def _escape(text: str) -> str:
    """Control, direction and other unprintable characters as `\\u001b`."""
    return "".join(c if c.isprintable() else
                   f"\\u{ord(c):04x}" if ord(c) < 0x10000 else f"\\U{ord(c):08x}"
                   for c in text)


def value(v, chars: int = VALUE_CHARS) -> str:
    """A stored value as SQL writes it. One that was cut, here or in the
    file, ends in `…` outside the quotes."""
    if not isinstance(v, str):
        return str(v)
    cut = len(v) > chars or len(v) >= F.MAX_VALUE_CHARS
    return "'" + _escape(v[:chars]).replace("'", "''") + "'" + ("…" if cut else "")


_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SQLITE_WORDS = frozenset({"ABORT", "COMMIT", "ESCAPE", "ISNULL", "NOTNULL", "ROLLBACK",
                           "TRANSACTION", "RETURNING"})


def _ident(name: str, kind: str) -> str:
    from truequery.adapters.mysql_builtins import RESERVED_WORDS
    if _PLAIN.fullmatch(name) and name.upper() not in RESERVED_WORDS | _SQLITE_WORDS:
        return name
    q = "`" if kind == "mysql" else '"'
    return q + F.shown(name).replace(q, q + q) + q


def _n(n: int | float) -> str:
    if 1 < n < 1.01:
        return "just over 1"
    return f"{n:,}" if isinstance(n, int) else f"{n:,.3g}" if n < 10 else f"{n:,.0f}"


def _pct(share: float) -> str:
    if share in (0, 1):
        return f"{share:.0%}"
    return f"{min(max(share * 100, 0.1), 99.9):.3g}%"


def _some(items: list[str], most: int, what: str = "more") -> str:
    """The first `most`, and how many more there are."""
    more = len(items) - most
    return ", ".join(items[:most]) + (f" and {more:,} {what}" if more > 0 else "")


def _day(at: str) -> str:
    return at[:10]


# -- the facts, put together ---------------------------------------------------------

@dataclass(eq=False)
class Table:
    db: "Database"
    name: str                    # as the catalog has it: schema.table
    entry: dict
    bare: str
    shown: str = ""              # as SQL writes it

    @property
    def measured(self) -> dict | None:
        return self.entry.get("measured")

    @property
    def rows(self) -> int | None:
        return (self.measured or {}).get("rows")

    @property
    def columns(self) -> dict:
        return self.entry["declared"]["columns"]

    def facts(self, column: str) -> dict:
        return ((self.measured or {}).get("columns") or {}).get(column) or {}

    def column(self, name: str) -> str | None:
        """The column as the table spells it."""
        return name if name in self.columns else next(
            (c for c in self.columns if c.lower() == name.lower()), None)

    @property
    def keys(self) -> list[tuple[list[str], bool]]:
        """[(columns, declared?)]"""
        declared = self.entry["declared"]["keys"]
        return [(k, True) for k in declared] + [
            (k, False) for k in (self.measured or {}).get("keys") or []
            if k not in declared]

    def col(self, name: str) -> str:
        return _ident(name, self.db.kind)

    def dot(self, column: str) -> str:
        return f"{self.shown}.{self.col(column)}"


@dataclass(eq=False)
class Database:
    """One facts file, or what a build that hasn't finished has so far."""
    doc: dict
    kind: str
    name: str
    tables: list[Table] = field(default_factory=list)
    unfinished: str = ""          # in words
    # columns that hold the same values: {(table, column): group}
    group: dict = field(default_factory=dict)
    at: dict = field(default_factory=dict)         # links by end
    wide: dict = field(default_factory=dict)       # ... of more columns
    copies: dict = field(default_factory=dict)
    ways: dict = field(default_factory=dict)       # cache of `_ways`

    def end(self, table: str, column: str):
        """What a link to this column is a link to: the column, or the
        group whose values it holds."""
        return self.group.get((table, column), (table, column))

    def members(self, end) -> list[dict]:
        return self.doc["groups"][end]["columns"] if isinstance(end, int) else \
            [{"table": end[0], "column": end[1]}]


@dataclass(eq=False)
class Facts:
    connection: str
    databases: list[Database]
    no_values: str = ""           # why there are none, in words

    @property
    def tables(self) -> list[Table]:
        return [t for db in self.databases for t in db.tables]

    def find(self, name: str) -> list[Table]:
        """The tables a name can mean: `orders`, `shop.orders`, quoted or
        not, in any case. The exact spelling wins."""
        for said in dict.fromkeys((name.strip(), _unquoted(name))):
            for same in (lambda a: a == said, lambda a: a.lower() == said.lower()):
                found = [t for t in self.tables if same(t.bare) or same(t.name)]
                if found:
                    return found
        return []


def _unquoted(name: str) -> str:
    parts = re.findall(r'"((?:[^"]|"")*)"|`((?:[^`]|``)*)`|([^."`]+)', name.strip())
    joined = ".".join(a.replace('""', '"') or b.replace("``", "`") or c
                      for a, b, c in parts)
    return joined if parts else name.strip()


def _database(doc: dict, kind: str, name: str, own: bool) -> Database:
    db = Database(doc, kind, name)
    prefix = name + "."
    for rel, entry in doc["tables"].items():
        bare = rel[len(prefix):] if rel.startswith(prefix) else rel
        shown = _ident(bare, kind)
        db.tables.append(Table(db, rel, entry, bare,
                               shown if own else f"{_ident(name, kind)}.{shown}"))
    for i, g in enumerate(doc["groups"]):
        for m in g["columns"]:
            db.group[m["table"], m["column"]] = i
    for link in doc["links"]:
        for side in ("from", "to"):
            end = link[side]
            if len(end["columns"]) == 1:
                db.at.setdefault(db.end(end["table"], end["columns"][0]), []
                                 ).append((link, side))
            else:
                db.wide.setdefault(end["table"], []).append((link, side))
    for c in doc["near_copies"]:
        for t in c["tables"]:
            db.copies.setdefault(t, []).append(c)
    return db


_EMPTY = {"tables": {}, "links": [], "groups": [], "near_copies": [], "cant_tell": [],
          "not_checked": [], "cant_tell_more": 0}


def _so_far(store: F.Store) -> dict:
    """The finished pieces of a build that was stopped, as a facts file."""
    doc = {k: type(v)() if k != "cant_tell_more" else 0 for k, v in _EMPTY.items()}
    for p in store.pieces():
        if p["piece"] == "table":
            doc["tables"][p["name"]] = p["table"]
        for k in ("links", "groups", "near_copies", "not_checked"):
            doc[k] += p.get(k) or []
    return doc


def make(connection: str) -> str:
    return f"truequery init --from-db {connection} --measure"


def load(root: str, name: str, connections: dict) -> Facts:
    """The connection's facts. Raises Unanswered. Connects to nothing."""
    try:
        target = F.resolve(root, name, connections, any_schema=True, must_exist=False)
        stores = F.stores_for(target)
    except F.FactsError as exc:
        raise Unanswered(str(exc)) from None
    out, unread = Facts(name, []), False
    try:
        for store in stores:
            meta, doc, left = store.meta(), store.facts(), ""
            pieces = F.PROGRESS in store.files()[0]
            if not doc:
                unread = unread or F.FACTS in store.files()[0]
                doc = _so_far(store) if pieces else {}
                if not doc or not doc["tables"]:
                    continue
                of = f" of {meta['tables']:,}" if isinstance(meta.get("tables"), int) \
                    else ""
                left = (f"The build isn't finished: {len(doc['tables']):,}{of} tables "
                        "are measured, and links aren't all worked out. "
                        f"`{make(name)}` goes on with it")
            doc = {**_EMPTY, **doc}
            db = _database(doc, str(meta.get("kind") or doc.get("kind") or target.kind),
                           str(doc.get("database") or meta.get("database") or ""),
                           os.path.basename(store.folder) == target.id)
            db.unfinished = left
            out.databases.append(db)
    except F.FactsError as exc:
        raise Unanswered(str(exc)) from None
    if not out.databases:
        raise Unanswered(
            f"connection {name}: the facts can't be read by this version of "
            f"TrueQuery. Measure again: {make(name)}" if unread else
            f"connection {name}: nothing is measured yet. Make the facts with "
            f"{make(name)} (it reads every table, so on a large database it can "
            "take hours)")
    if any(F.VALUE_FIELDS.keys() & c.keys() for t in out.tables
           for c in ((t.measured or {}).get("columns") or {}).values()):
        _hide_marked(root, connections, target, out)
    else:
        out.no_values = "no values are kept for this database"
    return out


def _hide_marked(root: str, connections: dict, target: F.Target, out: Facts) -> None:
    """Leave out the values of columns the project's contracts mark `pii:
    true` since the facts were measured: the file loses them only on the
    next run. A contract that can't be read could mark any column."""
    import yaml
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    folder, contracts, bad = os.path.join(root, "contracts"), [], ""
    inside = os.path.realpath(root)
    for file in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
        path = os.path.join(folder, file)
        if not file.endswith((".yaml", ".yml")):
            continue
        try:
            if os.path.realpath(path).startswith(inside + os.sep):
                with open(path, encoding="utf-8") as handle:
                    text = handle.read()
                # Only these lines matter, and reading 400 contracts as
                # contracts takes longer than the answer.
                got = yaml.load(text, loader) if "pii" in text else {}  # noqa: S506
            else:       # a link out of the project: the MCP server refuses it
                got = P.load_contract(path)
            contracts.append(got if isinstance(got, dict) else {})
        except (OSError, ValueError, RecursionError, yaml.YAMLError):
            bad = bad or file
    if bad:
        out.no_values = (f"no values shown: contracts/{F.shown(bad)} can't be read, and "
                         "it may mark columns pii: true")
        for db in out.databases:
            F.strip_values(db.doc)
        return
    for db in out.databases:
        F._hide_marked(db.doc["tables"], marked_by(contracts, root, connections, target))


# -- joins ------------------------------------------------------------------------------

DECLARED, MEASURED, SAME, LIFTED, SHARED, WEAK = range(6)     # best first


@dataclass(eq=False)
class Way:
    """One way to join `a` to `b` in one step."""
    a: Table
    b: Table
    a_cols: list[str]
    b_cols: list[str]
    rank: int
    link: dict | None = None
    a_rows: dict | None = None       # rows `a` has per value
    b_rows: dict | None = None
    share: float | None = None       # of a's values, found in b
    back: float | None = None
    via: str = ""                    # the column both point at, or stand for
    group: dict | None = None
    unique: bool | None = None       # the columns together are a key of `b`
    others: list[str] = field(default_factory=list)    # pairs that say the same

    @property
    def flipped(self) -> "Way":
        return Way(self.b, self.a, self.b_cols, self.a_cols, self.rank, self.link,
                   self.b_rows, self.a_rows, self.back, self.share, self.via, self.group)

    @property
    def order(self) -> tuple:
        at = [list(t.columns).index(c) if c in t.columns else 0 for t, c in (
            (self.a, self.a_cols[0]), (self.b, self.b_cols[0]))]
        return (self.rank, -_fit(self.a, self.a_cols[0], self.b, self.b_cols[0]),
                -(self.share or 0) - (self.back or 0), sum(at), at)

    def on(self, a: str = "", b: str = "") -> str:
        a, b = a or self.a.shown, b or self.b.shown
        return " AND ".join(f"{a}.{self.a.col(x)} = {b}.{self.b.col(y)}"
                            for x, y in zip(self.a_cols, self.b_cols))


def _bare_words(name: str) -> set[str]:
    return {w for w in words(name) if w not in ID_WORDS and not w.isdigit()}


def _fit(a: Table, x: str, b: Table, y: str) -> int:
    """How well two column names go together."""
    if x.lower() == y.lower():
        return 3
    xs, ys = _bare_words(x), _bare_words(y)
    if xs and xs == _bare_words(b.bare) or ys and ys == _bare_words(a.bare):
        return 2
    return 1 if xs & (ys | _bare_words(b.bare)) or ys & _bare_words(a.bare) else 0


def _numbers(link: dict, side: str) -> tuple:
    """(rows here per value, rows there, share of ours there, of theirs)."""
    per, got = link.get("rows_per_value") or {}, link.get("measured") or {}
    other = "to" if side == "from" else "from"
    shares = got.get("share"), got.get("share_back")
    return (per.get(side), per.get(other),
            *(shares if side == "from" else shares[::-1]))


def _link_rank(link: dict) -> int:
    return DECLARED if link["source"] == "declared" else \
        WEAK if link["kind"] == "no key" else MEASURED


def _ways(t: Table) -> dict[str, list[Way]]:
    """{another table: every one-step way to it, best first}. Two columns
    that only point at the same key are in `_shared`."""
    db = t.db
    if t.name in db.ways:
        return db.ways[t.name]
    by_name = {x.name: x for x in db.tables}
    out: dict[str, list[Way]] = {}

    def add(way: Way) -> None:
        out.setdefault(way.b.name, []).append(way)
    for link, side in db.wide.get(t.name, ()):
        other = link["to" if side == "from" else "from"]
        if other["table"] in by_name:
            add(Way(t, by_name[other["table"]], link[side]["columns"], other["columns"],
                    _link_rank(link), link, *_numbers(link, side)))
    for column in t.columns:
        end = db.end(t.name, column)
        group = db.doc["groups"][end] if isinstance(end, int) else None
        mine = next((m["rows_per_value"] for m in group["columns"]
                     if (m["table"], m["column"]) == (t.name, column)), None) \
            if group else None
        for m in group["columns"] if group else ():
            if m["table"] != t.name and m["table"] in by_name:
                add(Way(t, by_name[m["table"]], [column], [m["column"]], SAME, None,
                        mine, m["rows_per_value"], 1, 1, group=group))
        for link, side in db.at.get(end, ()):
            here = link[side]
            there = link["to" if side == "from" else "from"]
            direct = (here["table"], here["columns"][0]) == (t.name, column)
            a_rows, b_rows, share, back = _numbers(link, side)
            for m in db.members(db.end(there["table"], there["columns"][0])):
                whole = direct and (m["table"], m["column"]) == (
                    there["table"], there["columns"][0])
                if m["table"] not in by_name or m["table"] == t.name and (
                        not whole or side != "from"):
                    continue
                if whole or _link_rank(link) != WEAK:
                    add(Way(t, by_name[m["table"]], [column], [m["column"]],
                            _link_rank(link) if whole else LIFTED, link,
                            a_rows if direct else mine,
                            b_rows if whole else m.get("rows_per_value", b_rows),
                            share, back, via="" if whole else
                            f"{by_name[here['table']].dot(here['columns'][0])} = "
                            f"{by_name[there['table']].dot(there['columns'][0])}"))
    for other, ways in out.items():
        # The best of each pair of columns, and one for each group: what it
        # says holds for every pair in it.
        kept: dict[tuple, Way] = {}
        through: dict[tuple, Way] = {}
        for w in sorted(ways, key=lambda w: w.order):
            pair = (*w.a_cols, *w.b_cols)
            ends = tuple(db.end(t.name, c) for t, c in (
                (t, w.a_cols[0]), (w.b, w.b_cols[0])))
            if pair in kept:
                continue
            if w.rank in (SAME, LIFTED) and ends in through:
                through[ends].others.append(w.on())
                continue
            kept[pair] = w
            through.setdefault(ends, w)
        out[other] = list(kept.values())
    db.ways[t.name] = out
    return out


def _points_at(t: Table) -> dict:
    """{a key: [(this table's column, its rows per value)]} for the keys its
    columns point at, the groups they are in included."""
    out: dict = {}
    for column in t.columns:
        end = t.db.end(t.name, column)
        for link, side in t.db.at.get(end, ()):
            if side == "from" and link["kind"] != "no key":
                key = t.db.end(link["to"]["table"], link["to"]["columns"][0])
                # through its group only when the link isn't its own
                own = (link["from"]["table"], link["from"]["columns"][0]) == (
                    t.name, column)
                rows = (link.get("rows_per_value") or {}).get("from") if own else \
                    next((m["rows_per_value"] for m in t.db.members(end)
                          if (m["table"], m["column"]) == (t.name, column)), None)
                if (column, rows) not in out.setdefault(key, []):
                    out[key].append((column, rows))
    return out


def _shared(a: Table, b: Table, known: Iterable[Way]) -> list[Way]:
    """Columns of `a` and `b` that point at the same key."""
    if a.db is not b.db:
        return []
    seen = {(w.a_cols[0], w.b_cols[0]) for w in known}
    mine, theirs = _points_at(a), _points_at(b)
    out = []
    for key in mine.keys() & theirs.keys():
        spelled = sorted(a.db.members(key), key=lambda m: (m["table"], m["column"]))
        at = next((t for m in spelled for t in a.db.tables if t.name == m["table"]), None)
        if at is None:
            continue
        for (x, xr), (y, yr) in itertools.product(mine[key], theirs[key]):
            if (x, y) not in seen:
                seen.add((x, y))
                out.append(Way(a, b, [x], [y], SHARED, None, xr, yr,
                               via=at.dot(spelled[0]["column"])))
    return sorted(out, key=lambda w: w.order)


def _together(a: Table, b: Table, ways: list[Way]) -> Way | None:
    """Several of `ways` at once, when that gives every column of a key of
    `b` (or of `a`): joining on one of them alone repeats rows."""
    for x, y, pairs in ((a, b, [(w.a_cols[0], w.b_cols[0]) for w in ways]),
                        (b, a, [(w.b_cols[0], w.a_cols[0]) for w in ways])):
        for key, _declared in y.keys:
            found: dict[str, str] = {}
            for column in key:
                mine = next((p for p, q in pairs if q == column
                             and p not in found.values()), None)
                if mine:
                    found[column] = mine
            if len(key) > 1 and len(found) == len(key):
                one = {"mean": 1, "max": 1, "repeated": 0}
                many = None if sorted(found.values()) not in [
                    sorted(k) for k, _ in x.keys] else one
                way = Way(x, y, list(found.values()), list(found), SHARED,
                          a_rows=many, b_rows=one, unique=True)
                if x is a:
                    return way
                back = way.flipped
                back.unique = True
                return back
    return None


def _paths(a: Table, b: Table, weak: bool = False, only=None
           ) -> tuple[list[list[Way]], int]:
    """(the shortest paths of two steps or more, how many there are), or
    the shortest that pass `only`."""
    if a.db is not b.db:
        return [], 0

    def steps(t: Table) -> Iterator[Way]:
        for other, ways in _ways(t).items():
            if other != t.name and (weak or ways[0].rank != WEAK):
                yield ways[0]
    # How many steps each table is from `b`: what is too far is cut early.
    far, ring = {b.name: 0}, [b]
    for n in range(1, MAX_STEPS + 1):
        ring = [w.b for t in ring for w in steps(t) if w.b.name not in far
                and not far.update({w.b.name: n})]
    for length in range(2, MAX_STEPS + 1):
        found: list[list[Way]] = [[]]
        for left in range(length - 1, -1, -1):
            found = [[*path, w] for path in found for w in steps(path[-1].b if path else a)
                     if far.get(w.b.name, MAX_STEPS + 1) <= left
                     and (w.b is b) == (left == 0) and w.b is not a
                     and all(w.b is not s.b for s in path)][:MAX_TRIED]
        found = [p for p in found if only is None or only(p)]
        if found:
            found.sort(key=lambda p: (
                len(_repeated(p)), max(w.rank for w in p), sum(w.rank for w in p),
                -_covered(p), [w.b.shown for w in p]))
            return found[:MAX_PATHS], len(found)
    return [], 0


def _covered(path: list[Way]) -> float:
    """Roughly how much of both ends the path keeps."""
    return round(math.prod(w.share or 0 for w in path)
                 + math.prod(w.back or 0 for w in path), 4)


# -- saying it ------------------------------------------------------------------------

def _names(path: list[Way]) -> list[str]:
    """The tables of a path as its SQL calls them: a table joined to itself
    is `a` and `b`."""
    return ["a", "b"] if path[0].a is path[0].b else \
        [path[0].a.shown, *(w.b.shown for w in path)]


def _per(rows: dict, name_: str) -> str:
    return (f"{_n(rows['mean'])} {name_} rows per value on average, "
            f"{_n(rows['max'])} at most")


def _repeats(w: Way) -> str:
    """What one step does to the rows of both sides."""
    a, b, (one, two) = w.a_rows, w.b_rows, _names([w])
    if w.unique:
        key, of, other = (w.b_cols, w.b, one) if b else (w.a_cols, w.a, two)
        return (f"{' and '.join(of.col(c) for c in key)} together have no value twice in "
                f"{of.shown}, so one {other} row meets at most one {of.shown} row")
    if not a or not b:
        return "Rows per value weren't measured, so check whether rows repeat"
    if a["max"] <= 1 and b["max"] <= 1:
        return "One to one: no rows are repeated"
    if b["max"] <= 1:
        return f"{two} rows are REPEATED: {_per(a, one)}. {one} rows aren't"
    if a["max"] <= 1:
        return f"{one} rows are REPEATED: {_per(b, two)}. {two} rows aren't"
    return f"BOTH sides are repeated: {_per(b, two)}; {_per(a, one)}"


def _found(w: Way) -> str:
    if w.share is None or w.rank == SAME:
        return ""
    return (f"Values found on the other side: {_pct(w.share)} of "
            f"{w.a.dot(w.a_cols[0])}, {_pct(w.back)} of {w.b.dot(w.b_cols[0])}")


def _why(w: Way) -> str:
    """Where the step comes from."""
    if w.rank == DECLARED:
        return "Declared by the database"
    if w.group:
        n = len(w.group["columns"])
        return (f"Measured: both columns hold the same {_n(w.group['distinct'])} values"
                + (f", as {n} columns do" if n > 2 else "")
                + ". That doesn't say the tables are meant to join")
    if w.rank == SHARED:
        return (f"Both point at {w.via}" if w.via else "Each pair points at one key") + \
            "; the two weren't compared with each other, so check how many rows match"
    if w.rank == LIFTED:
        return f"Measured on {w.via}; the columns here hold the same values as those"
    why = (w.link.get("why") or [""])[0]
    return "Measured" + {
        "values": ", on the values alone: the names don't say it",
        "part of the name": ", on the values and a part of the name",
    }.get(why, "") + (
        ". Neither column is unique, so it may not be a link at all"
        if w.rank == WEAK else "")


def _notes(w: Way) -> list[str]:
    out = []
    link = w.link or {}
    if w.others:
        out.append(f"The same goes for {_some(w.others, 3)}. The columns hold the same "
                   "values, but not always in the same row, so choose by what they mean")
    if link.get("not_measured"):
        out.append(f"Not measured ({_reason(link['not_measured'])})")
    if link.get("small_table"):
        out.append(f"{w.b.shown if link['to']['table'] == w.b.name else w.a.shown} has "
                   "under 20 rows, too few to prove a key")
    if link.get("counted_on_join"):
        out.append("The two sides don't agree on which values are equal (such as 'a' "
                   "and 'A'), so the rows are those the join gives")
    for t, cols in ((w.a, w.a_cols), (w.b, w.b_cols)):
        nulls = max((t.facts(c).get("nulls") or 0 for c in cols), default=0)
        if nulls:
            out.append(f"{_n(nulls)} of {_n(t.rows or 0)} {t.shown} rows have no "
                       f"{' or '.join(t.col(c) for c in cols)} and never join")
    return out


def _reason(why: dict) -> str:
    return F.LIMITS.get(why["reason"], why["reason"])


def _repeated(path: list[Way]) -> list[int]:
    """Which of the path's tables (the first is 0) have rows that can come
    out more than once over all of it: something to their right, or left,
    has several rows per value. Not measured counts as several."""
    right, left = ([not rows or rows["max"] > 1 for rows in each] for each in (
        [w.b_rows for w in path], [w.a_rows for w in path]))
    return [i for i in range(len(path) + 1) if any(right[i:]) or any(left[:i])]


def _bad_sums(path: list[Way]) -> str:
    """What the repeated rows mean for a sum or a count, over the path."""
    names, more = _names(path), _repeated(path)
    if not more or any(not w.unique and not (w.a_rows and w.b_rows) for w in path):
        return ""
    exists = "or use EXISTS if you only check that a match exists"
    once = [n for i, n in enumerate(names) if i not in more]
    if not once:
        return ("So sums and counts come out too high on both sides: aggregate "
                f"{names[0]} and {names[-1]} to one row per join column first, {exists}")
    return (f"So only {' and '.join(once)} rows still come out once each. Don't sum or "
            f"count {' and '.join(names[i] for i in more)} rows after this join: "
            f"aggregate first, {exists}")


def _reason_lines(w: Way, indent: str) -> list[str]:
    return [f"{indent}{s}." for s in (_why(w), _repeats(w), _found(w), *_notes(w))
            if s]


def _way_block(w: Way, n: int) -> list[str]:
    a, b = ("a", "b") if w.a is w.b else ("", "")
    head = f"{n}. {w.on(a, b)}" + (" (b is the row a points at)" if a else "")
    last = _bad_sums([w])
    return [head, *_reason_lines(w, "   "), *([f"   {last}."] if last else [])]


def _path_block(path: list[Way], n: int) -> list[str]:
    out = [f"{n}. " + " -> ".join([path[0].a.shown, *(w.b.shown for w in path)]),
           f"   FROM {path[0].a.shown}"]
    out += [f"   JOIN {w.b.shown} ON {w.on()}" for w in path]
    for i, w in enumerate(path, 1):
        first, *rest = _reason_lines(w, "")
        out += [f"   Step {i}: {first} {rest[0] if rest else ''}".rstrip(),
                *(f"     {r}" for r in rest[1:])]
        others = [o.on() for o in _ways(w.a).get(w.b.name, ())
                  if o.rank != WEAK and o.on() != w.on()]
        if others:
            out.append(f"     {w.a.shown} and {w.b.shown} also join on "
                       f"{_some(others, BEST)}. Choose by what the columns mean.")
    last = _bad_sums(path)
    return out + ([f"   {last}."] if last else [])


def _size(t: Table) -> str:
    if t.entry["type"] == "view":
        return "a view, not measured"
    if t.rows is None:
        return f"not measured ({_reason(t.entry['not_measured'])})" \
            if "not_measured" in t.entry else "not measured"
    return F._plural(t.rows, "row") if t.rows else "EMPTY, no rows"


def _key_text(t: Table) -> str:
    keys = [k for k, _ in t.keys]
    return f"one row per {' + '.join(t.col(c) for c in keys[0])}" if keys else ""


def _dates(t: Table, most: int = 1) -> list[str]:
    """The ranges of its date columns, filled ones first in their order."""
    out = []
    for c in t.columns:
        got = t.facts(c)
        if isinstance(got.get("min"), str):
            out.append(f"{t.col(c)} {value(got['min'])} to {value(got['max'])}")
    return out[:most]


# -- names that are close ---------------------------------------------------------------

def _squeezed(name: str) -> str:
    return "".join(words(name))


def closest(name: str, names: Iterable[str], most: int = 5, least: float = 0.6
            ) -> list[str]:
    """Real names close to `name`, best first: by letters, by words in
    common, or one starting with the other."""
    want, mine = _squeezed(name), _bare_words(name) or set(words(name))
    scored, matcher = [], difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(want)
    for other in dict.fromkeys(names):
        its, theirs = _squeezed(other), _bare_words(other) or set(words(other))
        if not its or not want:
            continue
        both = len(mine & theirs)
        score = 0.95 * both / len(mine | theirs) if both else 0.0
        if both and (mine <= theirs or theirs <= mine):
            score = max(score, 0.7)
        short, long = sorted((want, its), key=len)
        if len(short) >= 4 and long.startswith(short):
            score = max(score, 0.7)
        matcher.set_seq1(its)
        if matcher.real_quick_ratio() > max(score, least) and \
                matcher.quick_ratio() > max(score, least):
            score = max(score, matcher.ratio())
        if score >= least:
            scored.append((-score, other.lower(), other))
    return [o for _s, _l, o in sorted(scored)[:most]]


def _close_tables(facts: Facts, name: str) -> list[Table]:
    bare = _unquoted(name).rpartition(".")[2]
    close = closest(bare, [t.bare for t in facts.tables])
    return [t for c in close for t in facts.tables if t.bare == c]


def _homes(facts: Facts, column: str) -> list[Table]:
    return [t for t in facts.tables if t.column(column)]


# -- search ------------------------------------------------------------------------------

_SMALL_WORDS = frozenset("""a an the of in on at by for to from with without and or not
is are was were be been being do does did have has had how many much what which who whom
whose when where why that this these those it its their there them they all any each every
per between into than then as if we our you your i me my us can could should would will
show list find give get tell please whether also more most least such""".split())


@dataclass(eq=False)
class Hit:
    table: Table
    words: dict[str, float] = field(default_factory=dict)     # best per word
    name: bool = False
    columns: dict[str, float] = field(default_factory=dict)
    values: dict[tuple, float] = field(default_factory=dict)  # (column, value)
    score: float = 0.0

    def add(self, word: str, weight: float) -> None:
        self.words[word] = max(weight, self.words.get(word, 0.0))


def _part(word: str, other: str) -> bool:
    """Whether one is a piece, or a usual short form, of the other: `cust`
    and `customer`, `order` in `orderref`, `qty` and `quantity`."""
    short, long = sorted((word, other), key=len)
    if len(short) >= 4 and (long.startswith(short) or short == word and word in other):
        return True
    if len(short) < 3 or short[0] != long[0] or short[-1] != long[-1]:
        return len(short) == 3 and short == word and long.startswith(short)
    if any(c in "aeiou" for c in short[2:]) or short[1] in "aeiou" and short[1] != long[1]:
        return False
    rest = iter(long)
    return all(c in rest for c in short)


def _question(text: str) -> list[tuple[str, str]]:
    """[(word, as typed)] without the small words."""
    typed = re.findall(r"[^\W_]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2",
                                          text[:MAX_QUESTION]))
    pairs = [(words(w)[0], w.lower()) for w in typed if words(w)]
    kept = [p for p in pairs if p[1] not in _SMALL_WORDS] or pairs
    return list(dict(kept).items())


def _hits(facts: Facts, asked: list[tuple[str, str]]) -> list[Hit]:
    tables, weights = facts.tables, {}
    vocabulary = {w for t in tables for n in (t.bare, *t.columns) for w in words(n)}
    for word, _ in asked:
        # `bathroom` and `bathcount`, `revenue` and `rev`: only when nothing
        # fits better.
        weights[word] = {v: 1.0 if v == word else 0.4 for v in vocabulary
                         if v == word or _part(word, v)} or {
            v: 0.2 for v in vocabulary if word[:4] == v[:4] and len(word[:4]) == 4
            or len(v) == 3 and word.startswith(v)}
    every = {w for w, _ in asked}
    looked = [(w, {w, typed}) for w, typed in asked]
    out = []
    for t in tables:
        hit, mine = Hit(t), words(t.bare)
        for word, known in weights.items():
            got = max((known.get(w, 0.0) for w in mine), default=0.0)
            if got:
                hit.name = True
                # The whole name, then a word of it, then a piece of a word.
                hit.add(word, 3 * got + (got == 1 and set(mine) <= every))
        for column in t.columns:
            its = words(column)
            for word, known in weights.items():
                got = max((known.get(w, 0.0) for w in its), default=0.0)
                if got:
                    weight = got * (2.6 if set(its) <= every else 1.5)
                    hit.columns[column] = hit.columns.get(column, 0.0) + weight
                    hit.add(word, weight)
        for column in t.columns:
            _value_hits(hit, column, t.facts(column).get("values") or (), looked, every)
        if hit.words:
            out.append(hit)
    count = {w: sum(w in h.words for h in out) for w in every}
    for h in out:
        h.score = sum(s * math.log(1 + len(tables) / count[w])
                      for w, s in h.words.items())
        if h.table.rows == 0:
            h.score *= 0.9
    return sorted(out, key=lambda h: (-round(h.score, 6), h.table.name))


def _value_hits(hit: Hit, column: str, values, looked, every: set[str]) -> None:
    texts = [v for v in values if isinstance(v, str)]
    joined = "\n".join(texts).lower()
    near = [(w, forms) for w, forms in looked if any(f in joined for f in forms)
            or len(w) > 5 and w[:5] in joined]
    for v in texts if near else ():
        its = words(v)
        for word, _ in near:
            whole = word in its
            if whole or len(word) >= 5 and any(
                    len(i) >= 5 and (i.startswith(word) or word.startswith(i))
                    for i in its):
                weight = (2.5 if set(its) <= every else 1.0) * (1 if whole else 0.4)
                hit.values[column, v] = hit.values.get((column, v), 0.0) + weight
                hit.add(word, weight)
    for v in values if len(texts) < len(values) else ():
        # A number of one or two digits is in half of all columns.
        if not isinstance(v, str) and str(v) in every and (
                len(str(v)) > 2 or column in hit.columns):
            hit.values[column, v] = 1.0
            hit.add(str(v), 1.0)


def _common_words(facts: Facts) -> set[str]:
    """Words in so many table names that sharing one says nothing."""
    count: dict[str, int] = {}
    for t in facts.tables:
        for w in _bare_words(t.bare):
            count[w] = count.get(w, 0) + 1
    most = max(4, len(facts.tables) // 8)
    return {w for w, n in count.items() if n > most}


def _own_keys(t: Table) -> set:
    """What its own single-column keys stand for: the group each is in, and
    the keys each points at one to one."""
    out = set()
    for key, _ in t.keys:
        if len(key) != 1:
            continue
        end = t.db.end(t.name, key[0])
        out.add(end)
        out |= {t.db.end(link["to"]["table"], link["to"]["columns"][0])
                for link, side in t.db.at.get(end, ()) if side == "from"
                and min(link.get("measured", {}).get(k, 0)
                        for k in ("share", "share_back")) >= SAME_THINGS
                and (link.get("rows_per_value") or {}).get("to", {}).get("max") == 1}
    return out


def _likeness(a: Table, b: Table, common: set[str]) -> str:
    """Why two tables should be compared before one is chosen, or ""."""
    if a.db is b.db and any(b.name in c["tables"] for c in a.db.copies.get(a.name, ())):
        return "columns"
    mine, its = _bare_words(a.bare), _bare_words(b.bare)
    both = (mine & its) - common
    if both and len(mine & its) * 2 >= len(mine | its):
        return "names"
    return "key" if a.db is b.db and _own_keys(a) & _own_keys(b) else ""


def _hit_lines(h: Hit) -> list[str]:
    t = h.table
    head = [_size(t), _key_text(t), *_dates(t)]
    out = [f"{t.shown}: " + ", ".join(x for x in head if x)]
    parts = ["table name"] if h.name else []
    if h.columns:
        best = sorted(h.columns, key=lambda c: -h.columns[c])
        parts.append(("columns " if len(best) > 1 else "column ") + _some(
            [t.col(c) + (" (EMPTY in every row)" if t.rows and
                         t.facts(c).get("nulls") == t.rows else "")
             for c in best], 5))
    if h.values:
        best = sorted(h.values, key=lambda k: (-h.values[k], k[0], str(k[1])))
        parts.append(("values " if len(best) > 1 else "value ") + _some(
            [f"{t.col(c)} = {value(v)}" for c, v in best], 3))
    out.append("  matches: " + "; ".join(parts))
    return out


def _copies_line(t: Table, listed: set[str], by_name: dict) -> str:
    """The table's near-copies that aren't listed next to it."""
    near, cut = [], []
    for c in t.db.copies.get(t.name, ()):
        for other in (by_name[n] for n in c["tables"] if n not in listed):
            text = f"{other.shown} ({_size(other)})"
            if c["kind"] != F.CUT_DOWN:
                near.append(text)
            else:
                cut.append(f"most of its columns are in {text}" if c["tables"][0] == t.name
                           else f"{text} has most of its columns from here")
    return "; ".join([*(["near-copy of " + _some(near, 3)] if near else []), *cut[:2]])


def search(facts: Facts, text: str) -> list[list[str]]:
    asked = _question(text)
    if not asked:
        raise Unanswered("facts search needs a word to look for")
    hits, common = _hits(facts, asked), _common_words(facts)
    blocks: list[list[str]] = []
    left, shown = list(hits), 0
    while left and shown < MAX_FOUND:
        first = left.pop(0)
        alike = [(h, why) for h in left
                 if (why := _likeness(first.table, h.table, common))][:ALIKE]
        for h, _ in alike:
            left.remove(h)
        close = [first, *(h for h, why in alike if why != "key")]
        group = [*close, *(h for h, why in alike if why == "key")]
        shown += len(group)
        if len(close) > 1:
            blocks.append(["These look alike. Compare before you choose:"])
        listed = {h.table.name for h in group}
        for h in group:
            t, block = h.table, _hit_lines(h)
            if h in close and len(close) > 1:
                others = {c.lower() for o in close if o is not h for c in o.table.columns}
                only = [t.col(c) for c in t.columns if c.lower() not in others]
                block.append("  only here: " + (_some(only, 8) if only else
                                                "no column the others don't have"))
            elif h is not first:
                block.append(f"  same key values as {first.table.shown}: about the same "
                             "things, with other columns")
            rest = _copies_line(t, listed, {x.name: x for x in t.db.tables})
            if rest:
                block.append("  " + rest)
            if len(close) > 1 and h in close:
                blocks[-1] += ["- " + block[0], *block[1:]]
            else:
                blocks.append(block)
    if left:
        blocks.append([f"{len(left):,} more tables match less well and aren't listed. Ask "
                       "again with a word that tells them apart."])
    missed = [typed for w, typed in asked if not any(w in h.words for h in hits)]
    if missed:
        blocks.append(_not_found(facts, missed, bool(hits)))
    return blocks


def _not_found(facts: Facts, missed: list[str], some: bool) -> list[str]:
    said = ", ".join(_escape(m) for m in missed)
    out = [f"Nothing matches {said}." if some else f"Nothing matched: {said}."]
    if facts.no_values:
        out.append(f"Only names were searched: {facts.no_values}.")
    else:
        out.append("A value can only be found when its column has at most "
                   f"{F.MAX_VALUES} different values and isn't personal or long text.")
    if not some:
        names = [n for t in facts.tables for n in (t.bare, *t.columns)]
        close = [c for m in missed for c in closest(m, names, 3)]
        if close:
            out.append("Closest names: " + ", ".join(F.shown(c) for c in
                                                     dict.fromkeys(close)) + ".")
        else:
            some_tables = sorted(t.shown for t in facts.tables)
            out.append(f"Tables here: {_some(some_tables, 20)}.")
    return out


# -- one table ----------------------------------------------------------------------------

def _column_line(t: Table, name: str, chars: int = LIST_CHARS) -> str:
    spec, got = t.columns[name], t.facts(name)
    out = [spec["native"] or spec["type"]]
    if spec.get("generated"):
        out.append("computed by the database")
    if not got:
        return f"{t.col(name)}  " + ", ".join(out)
    if "not_measured" in got:
        out.append(f"not measured ({_reason(got['not_measured'])})")
    nulls, rows = got.get("nulls"), t.rows or 0
    if rows and nulls == rows:
        return f"{t.col(name)}  {', '.join(out)}, EMPTY in every row"
    if nulls:
        out.append(f"{_n(nulls)} of {_n(rows)} empty ({_pct(nulls / rows)})")
    distinct = got.get("distinct")
    if distinct is not None and rows:
        out.append("no value twice, apart from the empty cells"
                   if got.get("unique_where_filled") else
                   "no value twice" if distinct == rows and rows > 1 else
                   f"{_n(distinct)} different" if distinct > 1 else "always the same")
    if got.get("personal"):
        why = got["personal"]
        out.append("no values kept: " + (f"looks personal {why}" if why == F.PERSONAL[0]
                                         else why))
    elif _run(got.get("values")):
        out[-1] += f": every whole number from {got['min']} to {got['max']}"
    elif "values" in got:
        listed, used = [], 0
        if "min" in got and chars == LIST_CHARS and distinct > 12:
            chars //= 4                     # numbers: the range says the rest
            out[-1] += f", {value(got['min'])} to {value(got['max'])}"
        for v in got["values"]:
            text = value(v)
            if used + len(text) > chars:
                break
            listed.append(text)
            used += len(text) + 2
        more = len(got["values"]) - len(listed)
        text = ", ".join(listed) + (f" and {more:,} more" if more else "")
        out[-1] += f": {text}"
        low = [v.lower().strip() for v in got["values"] if isinstance(v, str)]
        if len(set(low)) < len(low):
            out.append("some differ only in case or spaces")
    elif "min" in got:
        out.append(f"{value(got['min'])} to {value(got['max'])}")
    return f"{t.col(name)}  " + ", ".join(out)


def _run(values) -> bool:
    """Whether a value list is whole numbers with none left out."""
    return bool(values) and len(values) > 6 and all(type(v) is int for v in values) \
        and values[-1] - values[0] == len(values) - 1


def _wrapped(line: str, indent: str, width: int = 1_500) -> list[str]:
    """A very long line in pieces a page can hold."""
    out = []
    while len(line) > width:
        at = line.rfind(", ", 0, width)
        at = at + 1 if at > 0 else width
        out.append(line[:at])
        line = indent + line[at:].lstrip()
    return [*out, line]


def _join_line(w: Way) -> str:
    """A link in the list of `table NAME`; `w.a` is that table."""
    left = ", ".join(w.a.col(c) for c in w.a_cols)
    right = ", ".join(w.b.dot(c) for c in w.b_cols)
    a, b = w.a_rows, w.b_rows
    if not a or not b:
        what = "rows per value not measured"
    elif b["max"] <= 1:
        what = "one to one" if a["max"] <= 1 else \
            f"one {w.b.shown} row for up to {_n(a['max'])} rows here ({_n(a['mean'])} " \
            "on average)"
    else:
        what = f"REPEATS the rows here: {_per(b, w.b.shown)}"
    source = "declared" if w.rank == DECLARED else {
        "values": "by the values alone", "part of the name": "by a part of the name"
    }.get(((w.link or {}).get("why") or [""])[0], "")
    if w.rank == LIFTED:
        source = f"measured on {w.via}, same values"
    share = "" if w.share is None else \
        f"matched: {_pct(w.share)} of the values here, {_pct(w.back)} of theirs"
    notes = [f"the same for {len(w.others)} more pairs"] if w.others else []
    w = replace(w, others=[])
    notes += [n for n in _notes(w) if " never join" not in n]
    return f"{left} = {right}: " + "; ".join(x for x in (what, share, source, *notes) if x)


def _missing_lines(t: Table, links: bool) -> list[str]:
    """What wasn't measured that touches this table, or every table."""
    db, out = t.db, []
    if db.unfinished:
        out.append(db.unfinished + ".")
    if "not_measured" in t.entry:
        out.append(f"{t.shown} wasn't measured: {_reason(t.entry['not_measured'])}.")
    if t.entry["type"] == "view":
        out.append(f"{t.shown} is a view: views aren't measured, so it has no links.")
    if links and t.rows == 0:
        out.append(f"{t.shown} has no rows, so no values to find a link by.")
    if links and F.links_left(db.doc):
        out.append(f"Links: {F.links_left(db.doc)}.")
    by: dict[tuple, list] = {}
    for m in db.doc["not_checked"]:
        if m.get("table") == t.name and not (m["reason"] in F.LIMITS and "count" in m
                                             and links):
            by.setdefault((m["what"], _reason(m)), []).append(m)
    for (what, reason), each in by.items():
        cols = list(dict.fromkeys(t.col(c) for m in each for c in m.get("columns") or ()))
        n = sum(m.get("count", 1) for m in each)
        out.append(f"Not measured: {n:,} {what}" if n > 1 else f"Not measured: {what}")
        out[-1] += (f" of {_some(cols, 6)}" if cols else "") + f" ({reason})."
    return out


def _fits(t: Table, column: str) -> list[tuple[Table, str]]:
    """The keys whose numbers cover this column's, those with about as many
    first. Any column of small numbers fits a key that counts 1, 2, 3."""
    mine, out = t.facts(column), []
    if not isinstance(mine.get("min"), (int, float)):
        return []
    for k in t.db.tables:
        for key, _ in k.keys:
            its = k.facts(key[0])
            if k is t or len(key) > 1 or not isinstance(its.get("min"), (int, float)) \
                    or its["min"] > mine["min"] or its["max"] < mine["max"] \
                    or its["distinct"] < 0.95 * (its["max"] - its["min"] + 1) \
                    or not (idish(column) or 2 * mine["distinct"] >= its["distinct"]):
                continue
            out.append((abs(its["distinct"] - mine["distinct"]), k.shown, key[0], k))
    return [(k, c) for _, _, c, k in sorted(out, key=lambda f: f[:3])]


def _range(t: Table, column: str) -> str:
    got = t.facts(column)
    return f"{value(got['min'])} to {value(got['max'])}"


def _cant_tell(t: Table) -> list[str]:
    out = []
    for c in (c for c in t.db.doc["cant_tell"] if c["table"] == t.name):
        line = (f"- {t.dot(c['column'])} may point at another table's key. Its values fit "
                f"{F._plural(c['keys_that_fit'], 'key')}, and nothing says which")
        fits = _fits(t, c["column"])
        if fits:
            line += (f". It holds {_range(t, c['column'])}; closest in number: " + _some(
                [f"{k.dot(key)} ({_range(k, key)})" for k, key in fits[:3]], 3))
        out.append(line)
    return out


def _copy_lines(t: Table, c: dict, by_name: dict) -> list[str]:
    """How a near-copy differs, in full."""
    i = c["tables"].index(t.name)
    other = by_name[c["tables"][1 - i]]
    what = f"{other.shown} ({_size(other)})"
    out = [f"- {'cut-down copy' if c['kind'] == F.CUT_DOWN else 'near-copy'}: {what}; "
           f"{_n(len(c['columns']))} columns the same"]
    for x, cols in ((t, c["only_in"][i]), (other, c["only_in"][1 - i])):
        if cols:
            out.append(f"  only in {x.shown}: {_some([x.col(n) for n in cols], 12)}")
    for d in c["dates"][:2]:
        ours, its = t.facts(d), other.facts(other.column(d) or d)
        if "min" in ours and "min" in its:
            out.append(f"  {t.col(d)}: here {value(ours['min'])} to {value(ours['max'])}, "
                       f"there {value(its['min'])} to {value(its['max'])}")
    if c.get("key"):
        mine, its = c["key"]["share"][i], c["key"]["share"][1 - i]
        key = " + ".join(t.col(k) for k in c["key"]["columns"])
        out.append(f"  {key}: {_pct(mine)} of the values here are there too, {_pct(its)} "
                   "back" + (". Stacking both (UNION ALL) counts those twice"
                             if mine else ""))
    return out


def table(facts: Facts, name: str) -> list[list[str]]:
    found = facts.find(name)
    if not found:
        head, _, column = _unquoted(name).rpartition(".")
        owners = [t for t in facts.find(head) if t.column(column)] if head else []
        if owners:
            return [_one_column(t, t.column(column)) for t in owners]
        raise Unanswered(_no_such_table(facts, name))
    if len(found) > 1:
        return [_several(found)]
    [t] = found
    by_name = {x.name: x for x in t.db.tables}
    at = f", measured {t.measured['at'][:16].replace('T', ' ')} UTC" if t.measured else ""
    head = [f"{t.shown}: {_size(t)}, {F._plural(len(t.columns), 'column')}{at}"]
    spelled = [(" + ".join(t.col(c) for c in key), declared) for key, declared in t.keys]
    for title, which in (("declared", True), ("measured: no value twice, but the database "
                                              "doesn't enforce it", False)):
        mine = [k for k, declared in spelled if declared is which]
        if mine:
            head.append(f"One row per {_some(mine[:1], 1)} ({title})"
                        + (f". Also unique: {_some(mine[1:], 5)}" if mine[1:] else ""))
    if t.measured and not t.keys:
        head.append("No key: no column (or pair tried) is unique"
                    + (", or too few rows to tell" if (t.rows or 0) < 20 else ""))
    blocks = [head]
    missing = _missing_lines(t, links=True)
    if missing:
        blocks.append(missing)
    alike = [line for c in t.db.copies.get(t.name, ())
             for line in _copy_lines(t, c, by_name)]
    common = _common_words(facts)
    copied = {n for c in t.db.copies.get(t.name, ()) for n in c["tables"]}
    similar = [x for x in facts.tables if x is not t and x.name not in copied
               and _likeness(t, x, common) == "names"]
    if similar:
        alike.append("- similar names: " + _some(
            [f"{x.shown} ({_size(x)})" for x in similar], 6))
    if alike:
        blocks += _listed("Look-alikes", alike)
    ways = _ways(t)
    joins = [w for name_, each in ways.items() for w in each if w.rank != SAME
             and name_ != t.name] + ways.get(t.name, [])
    for title, kept in (
            ("Joins", [w for w in joins if w.rank in (DECLARED, MEASURED)]),
            ("More joins, through columns that hold the same values",
             [w for w in joins if w.rank == LIFTED])):
        kept.sort(key=lambda w: (w.rank, (w.b_rows or {}).get("max", 2) > 1,
                                 w.a_cols, w.b.shown))
        if kept:
            blocks += _listed(title, ["- " + _join_line(w) for w in kept])
    weak = [w.on() for w in joins if w.rank == WEAK]
    if weak:
        blocks.append(["Values in common, unique on neither side (probably not a join): "
                       + _some(weak, 5)])
    same = _same_values(t, by_name)
    if same:
        blocks += _listed("Columns that hold the same values elsewhere (they join; that "
                          "doesn't say the tables are meant to)", same)
    maybe = _cant_tell(t)
    if maybe:
        blocks += _listed("Can't tell", maybe)
    if not (joins or same) and t.measured:
        blocks.append(["No links found to or from this table."])
    if facts.no_values and t.measured:
        blocks.append([f"Values: {facts.no_values}."])
    columns = [x for c in t.columns
               for x in _wrapped("  " + _column_line(t, c), "    ")]
    return [*blocks, *_listed("Columns", columns)]


def _same_values(t: Table, by_name: dict) -> list[str]:
    """One line per group its columns are in: the best column of each other
    table, never every pair."""
    mine: dict[int, list[str]] = {}
    for column in t.columns:
        end = t.db.end(t.name, column)
        if isinstance(end, int):
            mine.setdefault(end, []).append(column)
    out = []
    for end, columns in mine.items():
        others: dict[str, list] = {}
        for m in t.db.members(end):
            if m["table"] != t.name and m["table"] in by_name:
                others.setdefault(m["table"], []).append(m)
        if not others:
            continue
        best = []
        for other, members in others.items():
            x = by_name[other]
            members.sort(key=lambda m: -max(_fit(t, c, x, m["column"]) for c in columns))
            first, most = members[0], members[0]["rows_per_value"]["max"]
            best.append((-max(_fit(t, c, x, first["column"]) for c in columns), x.shown,
                         x.dot(first["column"])
                         + (f" (up to {_n(most)} rows per value)" if most > 1 else "")
                         + (f" (and {len(members) - 1} more there)" if members[1:] else "")))
        out.append(f"- {', '.join(t.col(c) for c in columns)}: the same "
                   f"{_n(t.db.doc['groups'][end]['distinct'])} values as "
                   + _some([text for *_, text in sorted(best)], 8, "more tables"))
    return out


def _listed(title: str, lines: list[str]) -> list[list[str]]:
    """A list that may be cut between any two lines by a page."""
    return [[title + ":", lines[0]], *([line] for line in lines[1:])]


def _one_column(t: Table, column: str) -> list[str]:
    """Everything about one column: the whole list of values."""
    out = [f"{t.shown}: {_size(t)}",
           *_wrapped(_column_line(t, column, 10 ** 6), "  ")]
    ways = [w for each in _ways(t).values() for w in each
            if column in w.a_cols and w.rank != SAME]
    return out + ["- " + _join_line(w) for w in ways[:20]]


def _several(found: list[Table]) -> list[str]:
    return [f"{len(found)} tables have this name. Ask again with one of these:",
            *(f"- {t.shown if t.shown != t.bare else _qualified(t)}: {_size(t)}, "
              f"{F._plural(len(t.columns), 'column')}" for t in found)]


def _qualified(t: Table) -> str:
    return f"{_ident(t.db.name, t.db.kind)}.{_ident(t.bare, t.db.kind)}"


def _no_such_table(facts: Facts, name: str) -> str:
    close = _close_tables(facts, name)
    said = F.shown(_unquoted(name))
    return f"no table {said} in the facts" + (
        f". Closest: {', '.join(t.shown for t in close)}" if close else
        f" ({F._plural(len(facts.tables), 'table')}; a facts search finds one by a word)"
    ) + "".join(f". {db.unfinished}" for db in facts.databases if db.unfinished)


# -- a path between two tables ----------------------------------------------------------------

def path(facts: Facts, one: str, two: str) -> list[list[str]]:
    ends = []
    for name in (one, two):
        found = facts.find(name)
        if not found:
            raise Unanswered(_no_such_table(facts, name))
        if len(found) > 1:
            return [_several(found)]
        ends += found
    a, b = ends
    if a.db is not b.db:
        return [[f"{a.shown} and {b.shown} are in two databases. Their columns weren't "
                 "compared, so whether they join isn't known."]]
    direct = _ways(a).get(b.name, [])
    strong = [w for w in direct if w.rank != WEAK]
    weak = [w for w in direct if w.rank == WEAK]
    shared = _shared(a, b, direct) if a is not b else []
    blocks = []
    if a is not b:
        blocks += [[f"{a.shown} and {b.shown} are look-alikes. Check whether you need one "
                    "of them, or both stacked, rather than a join:",
                    *_copy_lines(a, c, {t.name: t for t in a.db.tables})]
                   for c in a.db.copies.get(a.name, ()) if b.name in c["tables"]]
    # One column of a key of two repeats rows on both sides; both together
    # don't. Neither does a table between the two that has one row per pair.
    paths, count = [], 0
    if a is not b and not any(_keeps([w]) for w in [*strong, *shared]):
        both = _together(a, b, [w for w in [*strong, *shared, *weak]
                                if len(w.a_cols) == 1])
        if both:
            strong = [both, *strong]
        else:
            paths, count = _paths(a, b, only=_keeps if strong or shared else None)
            if not (strong or shared or paths or weak):
                paths, count = _paths(a, b, weak=True)
    # Next to a join that repeats one side at most, those that repeat both
    # are a line, not a choice.
    worse = [w for w in shared if not _keeps([w])] if any(
        _keeps([w]) for w in [*strong, *shared]) else []
    shared = [w for w in shared if w not in worse]
    if strong or shared:
        blocks += _ways_blocks(a, b, [*strong, *shared], paths)
    if paths:
        blocks += _paths_blocks(a, b, paths, count, bool(strong or shared))
    if worse:
        blocks.append(["Both tables also have a column for the same key, which repeats "
                       "rows on both sides: " + _some([w.on() for w in worse], BEST)
                       + "."])
    if weak and not strong:
        said = "values in common, but unique on neither side, so probably not the join"
        if shared or paths:
            blocks.append([f"Also {said}: {_some([w.on() for w in weak], BEST)}."])
        else:
            blocks.append([f"{a.shown} to {b.shown}: only columns with {said}:"])
            blocks += [_way_block(w, n) for n, w in enumerate(weak[:BEST], 1)]
    missing = list(dict.fromkeys(_missing_lines(a, True) + _missing_lines(b, True)))
    if not (strong or shared or paths or weak):
        blocks += _no_path(a, b, missing)
    elif missing:
        blocks.append(["There may be more than this:", *missing])
    return blocks


def _keeps(path: list[Way]) -> bool:
    """Whether the rows of one table at least come out once each."""
    return len(_repeated(path)) <= len(path) or any(
        not w.unique and not (w.a_rows and w.b_rows) for w in path)


def _ways_blocks(a: Table, b: Table, ways: list[Way], paths: list[list[Way]]
                 ) -> list[list[str]]:
    kept, more = ways[:BEST], len(ways) - BEST
    if len(ways) == 1:
        head = f"{a.shown} to {b.shown}: one way to join in one step."
    else:
        head = (f"{a.shown} to {b.shown}: {len(ways)} ways to join in one step, best "
                "supported first. The right one depends on what the columns mean.")
    if paths:
        head += (f" {'It' if len(ways) == 1 else 'Each'} pairs every {a.shown} row with "
                 f"every {b.shown} row of one value. A path through "
                 f"{' and '.join(w.b.shown for w in paths[0][:-1])} doesn't: see below.")
    blocks = [[head]]
    apart: list[Way] = []
    for w in ways if not paths and not _keeps([ways[0]]) else ():
        if not any(w.a_cols[0] == o.a_cols[0] or w.b_cols[0] == o.b_cols[0]
                   for o in apart):
            apart.append(w)
    if len(apart) > 1:
        blocks.append(["Each alone repeats rows on both sides. If they mean the same in "
                       "both tables, join on all of them at once, which repeats fewer: "
                       + " AND ".join(w.on() for w in apart[:4])])
    blocks += [_way_block(w, n) for n, w in enumerate(kept, 1)]
    if more > 0:
        blocks.append([f"{more:,} more: " + _some(
            [w.on() for w in ways[BEST:]], 6)])
    return blocks


def _paths_blocks(a: Table, b: Table, paths: list[list[Way]], count: int, also: bool
                  ) -> list[list[str]]:
    steps = len(paths[0])
    middles = list(dict.fromkeys(" -> ".join(w.b.shown for w in p[:-1]) for p in paths))
    head = (f"{a.shown} to {b.shown} through another table. " if also else
            f"{a.shown} to {b.shown}: no link from one to the other. ") + (
        f"There is one path of {steps} steps, through {middles[0]}." if count == 1 else
        f"{count:,} paths of {steps} steps, equally short, through "
        f"{_some(middles, 8)}. Those that repeat rows of the fewest tables come first; "
        "which one is right depends on what the tables in the middle mean."
    ) + " Longer paths aren't listed."
    blocks = [[head], *(_path_block(p, n) for n, p in enumerate(paths, 1))]
    if count > len(paths):
        blocks.append([f"{count - len(paths):,} more aren't listed."])
    return blocks


def _no_path(a: Table, b: Table, missing: list[str]) -> list[list[str]]:
    if a is b:
        out = [f"No column of {a.shown} was found to point at {a.shown} itself."]
    else:
        out = [f"No path from {a.shown} to {b.shown} was found in up to {MAX_STEPS} "
               "steps."]
    if missing:
        out += ["That doesn't mean there is none, because not everything was measured:",
                *missing]
    else:
        out.append("Every pair of columns that could be a link was compared. A link the "
                   "values and the names don't show is still possible, and so is one of "
                   "two columns together that isn't declared.")
    out += [line for t in dict.fromkeys((a, b)) for line in _cant_tell(t)]
    if a is not b:
        linked = [c for c in a.columns if b.column(c)]
        if linked:
            checked = all(t.rows and not t.db.unfinished for t in (a, b))
            out.append(("In both tables by name, but not found to be a link: " if checked
                        else "In both tables by name, not checked as a link: ")
                       + _some([a.col(c) for c in linked], 10) + ".")
    return [out]


# -- an unknown name -------------------------------------------------------------------------

def name(facts: Facts, wrong: str) -> list[list[str]]:
    said = F.shown(_unquoted(wrong))
    head, _, last = _unquoted(wrong).rpartition(".")
    blocks = []
    tables = facts.find(wrong)
    if tables:
        blocks.append([f"{said} is a table here: " + ", ".join(
            f"{_qualified(t) if len(tables) > 1 else t.shown} ({_size(t)})"
            for t in tables)])
    inside = facts.find(head) if head else []
    for t in inside:
        column = t.column(last)
        if column:
            blocks.append([f"{t.shown} has the column {t.col(column)}."])
        else:
            close = closest(last, t.columns)
            blocks.append([f"{t.shown} has no column {F.shown(last)}. " + (
                f"Closest there: {', '.join(t.col(c) for c in close)}." if close else
                f"Its columns: {_some([t.col(c) for c in t.columns], 30)}.")])
    homes = [t for t in _homes(facts, last) if t not in inside]
    if homes:
        blocks.append([f"Column {F.shown(last)} is in: "
                       + _some([t.shown for t in homes], 20, "more tables")])
    if not tables and not inside:
        close = _close_tables(facts, wrong)
        if close:
            blocks.append(["Closest tables:", *(f"- {t.shown} ({_size(t)})"
                                                for t in close)])
    if not tables and not homes and not any(t.column(last) for t in inside):
        close = closest(last, (c for t in facts.tables for c in t.columns))
        close = [c for c in close if not any(t.column(c) for t in inside)]
        if close:
            blocks.append(["Closest columns:" if not inside else
                           "Closest columns in other tables:",
                           *(f"- {F.shown(c)} in " + _some(
                               [t.shown for t in _homes(facts, c)], 6, "more tables")
                             for c in close)])
    if not blocks:
        blocks.append([f"No table or column has a name close to {said} "
                       f"({F._plural(len(facts.tables), 'table')} looked at). "
                       "A facts search also looks in values."])
    return blocks


def hint(root: str, connection: str, connections: dict, unknown: tuple[str, str],
         sql: str) -> str:
    """For `verify --query`, after the database said a name doesn't exist:
    the closest real names, or "" (also when there are no facts). Names
    only. `unknown`: ("table" or "column", the name)."""
    kind, wrong = unknown
    try:
        facts = load(root, connection, connections)
    except Unanswered:
        return ""
    when = max((t.measured["at"] for t in facts.tables if t.measured), default="")
    tail = f" (facts measured {_day(when)})" if when else ""
    if kind == "table":
        if facts.find(wrong):
            return ""              # it was there when the facts were measured
        close = _close_tables(facts, wrong)
        return f"closest tables: {', '.join(t.shown for t in close)}{tail}" if close else ""
    last = _unquoted(wrong).rpartition(".")[2]
    # The query's own tables first: the names in it that are tables.
    used = {w.lower() for w in re.findall(r"\w+", sql)}
    mine = [t for t in facts.tables if t.bare.lower() in used]
    out = []
    for t in mine:
        close = closest(last, t.columns, 3)
        if close:
            out.append(f"in {t.shown}: {', '.join(t.col(c) for c in close)}")
    homes = [t.shown for t in _homes(facts, last) if t not in mine]
    if homes:
        out.append(f"{F.shown(last)} is in {_some(homes, 6, 'more tables')}")
    if not out:
        close = closest(last, (c for t in facts.tables for c in t.columns), 3)
        out = [f"{F.shown(c)} in {_some([t.shown for t in _homes(facts, c)], 3)}"
               for c in close]
    return f"closest columns: {'; '.join(out)}{tail}" if out else ""


# -- pages ----------------------------------------------------------------------------------------

def first_line(facts: Facts) -> str:
    days = sorted({_day(t.measured["at"]) for t in facts.tables if t.measured})
    when = "not measured" if not days else f"measured {days[0]}" + (
        f" to {days[-1]}" if days[-1] != days[0] else "")
    return (f"Connection {facts.connection}, {when}. Nobody has confirmed these facts, and "
            "later changes to the data aren't in them.")


def pages(head: str, blocks: list[list[str]], limit: int = PAGE_CHARS) -> list[str]:
    """The answer in pages of at most `limit` characters. A block stays
    whole when a page can hold it."""
    room = limit - len(head) - 80          # 80: the line about the next page
    parts: list[list[str]] = [[]]
    used = 0
    for block in blocks:
        for piece in _pieces(block, room):
            size = sum(len(line) + 1 for line in piece)
            if parts[-1] and used + size > room:
                parts.append([])
                used = 0
            parts[-1] += piece
            used += size
    out = []
    for n, lines in enumerate(parts, 1):
        tail = [] if len(parts) == 1 else [
            f"Page {n} of {len(parts)}." + (f" The next: --page {n + 1}"
                                            if n < len(parts) else " The end")]
        out.append("\n".join([head, *lines, *tail]))
    return out


def _pieces(block: list[str], room: int) -> Iterator[list[str]]:
    piece: list[str] = []
    used = 0
    for line in block:
        for part in [line[i:i + room - 1] for i in range(0, len(line), room - 1)] or [""]:
            if piece and used + len(part) + 1 > room:
                yield piece
                piece, used = [], 0
            piece.append(part)
            used += len(part) + 1
    if piece:
        yield piece


def connection_name(asked: str | None, config: dict) -> str:
    """The connection asked about: named, the default, or the only one."""
    connections = config.get("connections") or {}
    found = asked or config.get("default_connection") or (
        next(iter(connections)) if len(connections) == 1 else None)
    if not found:
        raise Unanswered("name a connection with --connection ("
                         + (", ".join(sorted(connections)) + " are declared"
                            if connections else "DATA.md declares none") + ")")
    return found


def answer(root: str, config: dict, question: str, args: list[str],
           connection: str | None = None, page: int = 1) -> tuple[int, str, str]:
    """(exit code, stdout, stderr). 0 answered, also when nothing matched;
    2 no facts, no such table, or no such page."""
    if any(len(a) > MAX_QUESTION for a in args):
        return 2, "", f"truequery: that is over {MAX_QUESTION} characters"
    try:
        facts = load(root, connection_name(connection, config),
                     config.get("connections") or {})
        blocks = {"search": search, "table": table, "path": path, "name": name
                  }[question](facts, *args)
    except Unanswered as exc:
        return 2, "", f"truequery: {exc}"
    unfinished = [[db.unfinished + "."] for db in facts.databases if db.unfinished]
    if question in ("search", "name"):
        blocks = unfinished + blocks
    found = pages(first_line(facts), blocks)
    if not 1 <= page <= len(found):
        return 2, "", (f"truequery: there is no page {page}: the answer has "
                       f"{F._plural(len(found), 'page')}")
    return 0, found[page - 1], ""
