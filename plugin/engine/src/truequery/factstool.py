"""`truequery facts search | table | path | name | map`, and the MCP tool
`truequery_facts`: what `init --from-db NAME --measure` found, asked one
question at a time.

Reads the facts file (`facts.py`), which columns the project's contracts
mark `pii: true`, and the dbt project's manifest (`dbtmanifest.py`: its
tests are shown as declared by the project, beside the database's own), and
nothing else: no database, no network, no model. It
never builds facts, never sees a query and never calls a fact confirmed.
The same question on the same file gives the same text.

Values from the data are printed on stdout only, between single quotes as
SQL writes them, with control characters escaped. Messages on stderr hold
names and counts.
"""

from __future__ import annotations

import contextlib
import difflib
import functools
import hashlib
import itertools
import json
import math
import os
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field, replace

from truequery import facts as F
from truequery import settings
from truequery import shellarg as SA
from truequery.measure import (ID_WORDS, MAX_KEY_LENGTH, MIN_KEY_ROWS, contract_marks, idish,
                               words)
from truequery.measurelinks import (
    COPIES_PER_TABLE, NAMED_SHARE, OVERLAP, PART_COVERS, VALUES_SHARE, core)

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
LIKE = 0.3               # score of a table that may hold the same thing
LIKE_VIA = 0.15          # ... of one that also resembles one of those
FADES = 2                # how fast a column says less the more tables have it
MANY = 40                # tables with a column: it can't tell a few of them apart
ENOUGH = 0.8             # shared columns' weight that counts half
BY_NAME = 0.35           # the same name, no column in common; 0.65 with some
AGREE = 3                # columns that links between two tables are on
MATCHES = 0.5            # ... each with so much of one side's values in the other
AGREED = 0.5             # ... what so many say, and 0.1 for each one more
TWO = 0.25               # ... and what two do
ONE_ROW = 0.4            # a link on a column without repeats in either table
LIKE_BEST = 0.4          # ... and against the best one's
LIKES_FOR = 10           # tables of a search that get a line of them
FEW_KINDS = 20           # values of a column that tells two such tables apart
MAX_LIKE = 8             # of them, for one table
FEW_LIKE = 4             # up to so many get a line with every difference
IN_MOST = 0.5            # a name that more of the tables have says nothing
IN_MOST_IDS = 0.9        # ... when it is an id's
MAX_SAME = 8             # names in both tables that `path` lists
SMALL_SCHEMA = 12        # in fewer tables than this, what two share is no rarer
MAP_GROUP = 8            # tables in one group of the map, at most
NAME_CHARS = 80          # of a name on the map; a longer one is cut in the middle
MAP_COLUMNS = 3          # names of columns only in one table, on the map
FEW_ROWS = MIN_KEY_ROWS  # under so many rows, the build doesn't look for a key


class Unanswered(Exception):
    """No answer, and why. No value in it. Exit 2."""


class NoFacts(Unanswered):
    """Nothing usable is measured for the connection."""


class NoConnection(Unanswered):
    """Several connections, and none named."""


# What the last answer was, for the MCP server's first line: its own words
# decide nothing, since the answer quotes names and values.
LAST: dict[str, bool] = {}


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


UNPRINTABLE = "a character in this name can't be printed, so it is shown as \\u..."


def _ident(name: str, kind: str) -> str:
    from truequery.adapters.mysql_builtins import RESERVED_WORDS
    if _PLAIN.fullmatch(name) and name.upper() not in RESERVED_WORDS | _SQLITE_WORDS:
        return name
    q = "`" if kind == "mysql" else '"'
    return q + _escape(name).replace(q, q + q) + q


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
    # What the dbt manifest's tests declare (`_dbt_overlay`): keys, not
    # null, allowed values, links. Shown only; no join claim rests on it.
    dbt: dict = field(default_factory=dict)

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

    def empty(self, key: list[str]) -> list[tuple[str, int | None]]:
        """The columns of a key that have empty cells, and how many: a
        UNIQUE column can be empty in any number of rows. None: not
        measured, and the database allows it."""
        out = []
        for c in key:
            nulls = self.facts(c).get("nulls")
            if nulls or nulls is None and self.columns.get(c, {}).get("nullable", True):
                out.append((c, nulls))
        return out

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

    @functools.cached_property
    def by_name(self) -> dict[str, "Table"]:
        return {x.name: x for x in self.tables}

    @functools.cached_property
    def in_group(self) -> list[dict[str, list[dict]]]:
        """For each group: {a table: its columns in the group, in order}."""
        out = []
        for g in self.doc["groups"]:
            mine: dict[str, list[dict]] = {}
            for m in g["columns"]:
                mine.setdefault(m["table"], []).append(m)
            out.append(mine)
        return out

    def members_in(self, end, only: Collection[str] | None) -> Iterable[dict]:
        """`members(end)`, in order, but only those of the tables in `only`
        (any order between tables): what a group says of a few tables costs
        no more than they have."""
        if only is None or not isinstance(end, int) or \
                len(only) >= len(self.doc["groups"][end]["columns"]):
            return [m for m in self.members(end) if only is None or m["table"] in only]
        mine = self.in_group[end]
        return [m for name in only for m in mine.get(name, ())]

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
    dbt: str = ""                 # the dbt manifest shown with the facts

    @functools.cached_property
    def alike(self) -> "_Alike":
        return _Alike(self.tables)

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
          "not_checked": [], "link_candidates": [], "same_names": [], "cant_tell_more": 0,
          "link_candidates_more": 0}


def _so_far(store: F.Store) -> dict:
    """The finished pieces of a build that was stopped, as a facts file."""
    doc = {k: type(v)() for k, v in _EMPTY.items()}
    for p in store.pieces():
        if p["piece"] == "table":
            doc["tables"][p["name"]] = p["table"]
        for k in ("links", "groups", "near_copies", "not_checked", "link_candidates"):
            doc[k] += p.get(k) or []
    return doc


def make(connection: str) -> str:
    # The name as one shell word that runs nothing (`<connection>` when it
    # has no such form).
    return f"truequery init --from-db {SA.arg(connection) or '<connection>'} --measure"


def load(root: str, name: str, connections: dict, values: bool = True) -> Facts:
    """The connection's facts. Raises Unanswered. Connects to nothing.
    Without `values` for an answer that prints none: no contract needs
    reading then."""
    try:
        target = F.resolve(root, name, connections, any_schema=True, must_exist=False)
        stores = F.stores_for(target)
    except F.FactsError as exc:
        raise Unanswered(str(exc)) from None
    out, unread, kept = Facts(name, []), False, True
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
            kept = kept and doc.get("values") is not False and \
                meta.get("values") is not False
            out.databases.append(db)
    except F.FactsError as exc:
        raise Unanswered(str(exc)) from None
    if not out.databases:
        raise NoFacts(
            f"connection {name}: the facts can't be read by this version of "
            f"TrueQuery. Measure again: {make(name)}" if unread else
            f"connection {name}: nothing is measured yet. Make the facts with "
            f"{make(name)} (it reads every table, so on a large database it can "
            "take hours)")
    _dbt_overlay(root, out)
    if not values:
        for db in out.databases:
            F.strip_values(db.doc)
    elif any(F.VALUE_FIELDS.keys() & c.keys() for t in out.tables
           for c in ((t.measured or {}).get("columns") or {}).values()):
        _hide_marked(root, connections, target, out)
    elif off := settings.facts_values_off():
        out.no_values = f"no values are kept or shown ({off})"
    elif not kept:
        out.no_values = "no values are kept for this database"
    return out


def _dbt_overlay(root: str, out: Facts) -> None:
    """Put what the dbt manifest's tests declare next to each table they
    are on. A manifest that can't be read adds nothing."""
    from truequery import dbtmanifest as DM, keylookup
    try:
        found, _, _ = keylookup.manifest_for(None, root, stale_check=False)
    except Exception:  # noqa: BLE001 - the facts stand without it
        return
    if found is None:
        return
    # A table of the facts is the relation a test is on only when both
    # name the same schema and table (`main.orders`): a bare name never
    # matches, so `raw.orders` shows nothing from a model built as
    # `analytics.orders`. Two relations with that schema and table lend
    # nothing.
    claimed: dict[str, set] = {}
    for rel in found.relations:
        if rel.schema:
            claimed.setdefault(f"{rel.schema}.{rel.name}".lower(), set()).add(
                rel.unique_id)
    tables: dict[str, list[Table]] = {}
    for t in out.tables:
        uid = claimed.get(t.name.lower()) if "." in t.name else None
        if uid and len(uid) == 1:
            tables.setdefault(next(iter(uid)), []).append(t)
    if not tables:
        return
    out.dbt = keylookup._shown(found.path, root)
    for fact in found.mapped():
        for t in tables.get(fact.relation.unique_id, ()):
            cols = [t.column(DM._unquote(c)) for c in fact.columns]
            if None in cols:
                continue
            if fact.fact == DM.KEY:
                keys = t.dbt.setdefault("keys", [])
                if cols not in keys:
                    keys.append(cols)
            elif fact.fact == DM.NOT_NULL:
                t.dbt.setdefault("not_null", set()).add(cols[0])
            elif fact.fact == DM.ALLOWED:
                t.dbt.setdefault("values", {})[cols[0]] = list(fact.values)
            else:
                # As the facts name the target, when it is one of their tables.
                there = tables.get(fact.to.unique_id, [])
                field_ = DM._unquote(fact.to_columns[0])
                to = there[0].dot(there[0].column(field_) or field_) if len(there) == 1 \
                    else f"{fact.to.qualified}.{field_}"
                links = t.dbt.setdefault("links", [])
                if (cols[0], to) not in links:
                    links.append((cols[0], to))


def _dbt_lines(t: Table) -> list[str]:
    """`table NAME`'s lines for the dbt manifest's keys and links."""
    out = []
    database = [k for k, declared in t.keys if declared]
    keys = [k for k in t.dbt.get("keys", []) if k not in database]
    if keys:
        out.append(f"One row per {_some([_spelled(t, k) for k in keys[:1]], 1)} "
                   "(declared by a dbt test, not enforced by the database)"
                   + (f". Also unique by dbt tests: "
                      f"{_some([_spelled(t, k) for k in keys[1:]], 5)}" if keys[1:] else ""))
    for column, to in t.dbt.get("links", []):
        out.append(f"{t.col(column)} -> {to}: declared by a dbt relationships test, "
                   "not by the database")
    return out


def _hide_marked(root: str, connections: dict, target: F.Target, out: Facts) -> None:
    """Leave out the values of columns the project's contracts mark `pii`
    since the facts were measured: the file loses them only on the next
    run. Marks that can't be relied on stop a build; here every value stays
    out then."""
    try:
        marks, bad = contract_marks(root, connections, target)
    except Exception as exc:  # noqa: BLE001 - whatever it is, the safe side
        bad, marks = f"contracts/ can't be read ({type(exc).__name__})", {}
    if bad:
        bad = " ".join(_escape(" ".join(bad.split())).split())
        out.no_values = f"no values shown: {bad[:400]}"
    for db in out.databases:
        if bad:
            F.strip_values(db.doc)
        else:
            F._hide_marked(db.doc["tables"], marks)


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
    # Measured as `b = a`. SQLite compares text with the left column's
    # rule, so the other way round can give other rows.
    turned: bool = False
    # Two columns that only share a third key: whether they compare text by
    # one rule isn't known, so what is unique in its own table may still meet
    # several rows.
    loose: bool = False
    # ... and the key is of another type: the texts 01001 and 1001 both equal
    # the number 1001, not each other.
    mixed: bool = False
    # The columns hold the same values as the two that were compared, but maybe
    # not all in the same spelling, and this join may tell spellings apart: what
    # was counted for those two doesn't hold here.
    unsure: bool = False

    @property
    def flipped(self) -> "Way":
        return Way(self.b, self.a, self.b_cols, self.a_cols, self.rank, self.link,
                   self.b_rows, self.a_rows, self.back, self.share, self.via, self.group,
                   turned=not self.turned, loose=self.loose, mixed=self.mixed,
                   unsure=self.unsure)

    @functools.cached_property
    def nothing(self) -> str:
        """Why this join returns no rows, or ""."""
        for t, cols in ((self.a, self.a_cols), (self.b, self.b_cols)):
            if t.rows == 0:
                return f"{t.shown} has no rows"
            empty = next((c for c in cols if t.rows
                          and t.facts(c).get("nulls") == t.rows), None)
            if empty:
                return f"{t.dot(empty)} is empty in all {_n(t.rows)} rows"
        if self.share == 0 or self.back == 0:
            a, b = (" + ".join(t.dot(c) for c in cols) for t, cols in (
                (self.a, self.a_cols), (self.b, self.b_cols)))
            return f"no value of {a} is in {b}"
        return ""

    @property
    def order(self) -> tuple:
        at = [list(t.columns).index(c) if c in t.columns else 0 for t, c in (
            (self.a, self.a_cols[0]), (self.b, self.b_cols[0]))]
        return (bool(self.nothing), self.rank, self.unsure,
                -_fit(self.a, self.a_cols[0], self.b, self.b_cols[0]),
                -(self.share or 0) - (self.back or 0), sum(at), at)

    def on(self, a: str = "", b: str = "") -> str:
        a, b = a or self.a.shown, b or self.b.shown
        pairs = [(f"{a}.{self.a.col(x)}", f"{b}.{self.b.col(y)}")
                 for x, y in zip(self.a_cols, self.b_cols)]
        return " AND ".join(" = ".join(p[::-1] if self.turned else p) for p in pairs)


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


ONE = {"mean": 1, "max": 1, "repeated": 0}        # rows per value


def _most(rows: dict | None, share: float | None = None) -> dict | None:
    """What is left of rows per value that were counted over more values
    than a join meets (its `share` of them): the most there can be."""
    return rows if not rows or rows["max"] <= 1 or share == 1 else \
        {"mean": None, "max": rows["max"]}


def _one_rule(link: dict) -> bool:
    """Both columns are text and call the same texts equal. All of a group
    have one rule, so any two that stand in for them do too."""
    rules = link.get("text_rules")
    return bool(rules) and rules["from"] == rules["to"]


def _agree(link: dict) -> bool:
    """Both columns call the same values equal, as far as they met: counted,
    and not `counted_on_join` unless by one rule. Else one value can meet
    several there that are different values in their own table."""
    return bool(link.get("rows_per_value")) and (
        not link.get("counted_on_join") or _one_rule(link))


def _holds_for(db: Database, link: dict, *ends: tuple) -> bool:
    """What was counted for a link holds for `ends` in the place of its own
    columns, whose values they hold: by one rule, or when all of the group are
    spelled alike. A file that doesn't say so is one from before that was
    counted."""
    own = [(link[e]["table"], link[e]["columns"][0]) for e in ("from", "to")]
    return _one_rule(link) or all(
        end in own or not isinstance(at := db.end(*end), int)
        or db.doc["groups"][at].get("same_spelling") is True for end in ends)


def _stand_in(db: Database, link: dict, side: str, table: str, column: str,
              share: float | None) -> dict | None:
    """Rows per value of a column where it joins for the link's own column
    on that side, whose values it holds (and `_holds_for` it). None: that
    wasn't counted."""
    own = link[side]["table"], link[side]["columns"][0]
    counted = (link.get("rows_per_value") or {}).get(side)
    if (table, column) == own:
        return counted
    rows, its = (next(m["rows_per_value"] for m in db.members(db.end(*c))
                      if (m["table"], m["column"]) == c) for c in ((table, column), own))
    if _agree(link):
        return _most(rows, share)
    # Counted on the join, so for the values: they say the rows too when both
    # columns have one row per value and compare in one way. The text rule is
    # one in all of a group.
    types = {t.columns[c]["type"] for t in db.tables
             for name, c in ((table, column), own) if t.name == name}
    return counted if len(types) == 1 and rows["max"] <= 1 and its["max"] <= 1 else None


def _link_rank(link: dict) -> int:
    return DECLARED if link["source"] == "declared" else \
        WEAK if link["kind"] == "no key" else MEASURED


def _ways(t: Table, only: Collection[str] | None = None) -> dict[str, list[Way]]:
    """{another table: every one-step way to it, best first}. Two columns
    that only point at the same key are in `_shared`. With `only`, to those
    tables alone: each list is the one it is without, worked out for them
    alone, and not kept."""
    db = t.db
    if t.name in db.ways:
        ways = db.ways[t.name]
        return ways if only is None else {n: w for n, w in ways.items() if n in only}
    every = by_name = db.by_name
    if only is not None:
        by_name = {n: every[n] for n in only if n in every}
    out: dict[str, list[Way]] = {}

    def add(way: Way) -> None:
        out.setdefault(way.b.name, []).append(way)
    for link, side in db.wide.get(t.name, ()):
        other = link["to" if side == "from" else "from"]
        if other["table"] in by_name:
            add(Way(t, by_name[other["table"]], link[side]["columns"], other["columns"],
                    _link_rank(link), link, *_numbers(link, side),
                    turned=side == "to"))
    for column in t.columns:
        end = db.end(t.name, column)
        group = db.doc["groups"][end] if isinstance(end, int) else None
        mine = next((m["rows_per_value"] for m in db.in_group[end].get(t.name, ())
                     if m["column"] == column), None) if group else None
        for m in db.members_in(end, only) if group else ():
            if m["table"] != t.name and m["table"] in by_name:
                add(Way(t, by_name[m["table"]], [column], [m["column"]], SAME, None,
                        mine, m["rows_per_value"], 1, 1, group=group))
        for link, side in db.at.get(end, ()):
            here = link[side]
            there = link["to" if side == "from" else "from"]
            direct = (here["table"], here["columns"][0]) == (t.name, column)
            share, back = _numbers(link, side)[2:]
            for m in db.members_in(db.end(there["table"], there["columns"][0]), only):
                whole = direct and (m["table"], m["column"]) == (
                    there["table"], there["columns"][0])
                if m["table"] not in by_name or m["table"] == t.name and (
                        not whole or side != "from"):
                    continue
                if whole or _link_rank(link) != WEAK:
                    counted = (_stand_in(db, link, side, t.name, column, share),
                               _stand_in(db, link, "to" if side == "from" else "from",
                                         m["table"], m["column"], back), share, back) \
                        if (holds := _holds_for(db, link, (t.name, column),
                                                (m["table"], m["column"]))) else ()
                    add(Way(t, by_name[m["table"]], [column], [m["column"]],
                            _link_rank(link) if whole else LIFTED, link, *counted,
                            via="" if whole else
                            f"{every[here['table']].dot(here['columns'][0])} = "
                            f"{every[there['table']].dot(there['columns'][0])}",
                            turned=side == "to", unsure=not holds))
    for other, ways in out.items():
        # The best of each pair of columns, and one for each group and number of
        # rows per value: what it says holds for every pair in it.
        kept: dict[tuple, Way] = {}
        through: dict[tuple, Way] = {}
        for w in sorted(ways, key=lambda w: w.order):
            pair = (*w.a_cols, *w.b_cols)
            ends = (w.unsure, *(rows and (rows["mean"], rows["max"])
                                for rows in (w.a_rows, w.b_rows)),
                    *(db.end(t.name, c) for t, c in (
                        (t, w.a_cols[0]), (w.b, w.b_cols[0]))))
            if pair in kept:
                continue
            if w.rank in (SAME, LIFTED) and ends in through and not w.nothing:
                through[ends].others.append(w.on())
                continue
            kept[pair] = w
            through.setdefault(ends, w)
        out[other] = list(kept.values())
    if only is None:
        db.ways[t.name] = out
    return out


def _points_at(t: Table) -> dict:
    """{a key: [(this table's column, its rows per value of the key, the
    share of its values the key has, of the key's it has, whether the two
    agree on equal values, their text rules)]} for the keys its columns point
    at, the groups they are in included."""
    out: dict = {}
    for column in t.columns:
        end = t.db.end(t.name, column)
        for link, side in t.db.at.get(end, ()):
            if side == "from" and link["kind"] != "no key":
                key = t.db.end(link["to"]["table"], link["to"]["columns"][0])
                # Another link may be to another column of the key's group.
                sure = _agree(link) and _holds_for(t.db, link, (t.name, column)) and (
                    not isinstance(key, int) or _one_rule(link)
                    or t.db.doc["groups"][key].get("same_spelling") is True)
                rules = link.get("text_rules")
                # through its group only when the link isn't its own
                own = (link["from"]["table"], link["from"]["columns"][0]) == (
                    t.name, column)
                rows = (link.get("rows_per_value") or {}).get("from") if own else \
                    next((m["rows_per_value"] for m in t.db.members(end)
                          if (m["table"], m["column"]) == (t.name, column)), None)
                found = (column, rows, *_numbers(link, side)[2:], sure,
                         rules and (rules["from"], rules["to"]))
                if found not in out.setdefault(key, []):
                    out[key].append(found)
    return out


def _exact(t: Table, column: str) -> bool:
    """Whole numbers only: equal or not by any rule."""
    return t.columns[column]["type"] == "integer" and bool(t.facts(column).get("whole"))


def _shared(a: Table, b: Table, known: Iterable[Way]) -> list[Way]:
    """Columns of `a` and `b` that point at the same key."""
    if a.db is not b.db:
        return []
    seen = {(w.a_cols[0], w.b_cols[0]) for w in known}
    mine, theirs = _points_at(a), _points_at(b)
    out = []
    for key in (k for k in mine if k in theirs):      # never in the order of a set
        spelled = sorted(a.db.members(key), key=lambda m: (m["table"], m["column"]))
        at = next((t for m in spelled for t in a.db.tables if t.name == m["table"]), None)
        if at is None:
            continue
        for (x, xr, *xs), (y, yr, *ys) in itertools.product(mine[key], theirs[key]):
            if (x, y) not in seen:
                seen.add((x, y))
                mixed = len({t.columns[c]["type"] for t, c in (
                    (a, x), (b, y), (at, spelled[0]["column"]))}) > 1
                rules = xs[3] and ys[3] and (*xs[3], *ys[3])
                if mixed or 1 not in (xs[0], ys[0]) or not (xs[2] and ys[2]) or \
                        rules and len(set(rules)) > 1:
                    # They may share values the key doesn't have, or call others
                    # equal than it does: not counted.
                    xr, yr = (ONE if _alone(t, c) else None for t, c in ((a, x), (b, y)))
                # Who has every value of the key meets all of the other's.
                out.append(Way(a, b, [x], [y], SHARED, None, _most(xr, ys[1]), _most(yr, xs[1]),
                               via=at.dot(spelled[0]["column"]), mixed=mixed,
                               loose=not (_exact(a, x) and _exact(b, y)
                                          or rules and rules[0] == rules[2])))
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
                many = None if sorted(found.values()) not in [
                    sorted(k) for k, _ in x.keys] else ONE
                first = next(w for w in ways if (found[key[0]], key[0]) in (
                    (w.a_cols[0], w.b_cols[0]), (w.b_cols[0], w.a_cols[0])))
                way = Way(x, y, list(found.values()), list(found), SHARED,
                          a_rows=many, b_rows=ONE, unique=True,
                          turned=first.turned is (x is a),
                          loose=any(w.loose or w.unsure or w.link and not _agree(w.link)
                                    for w in ways if {(w.a_cols[0], w.b_cols[0]),
                                                      (w.b_cols[0], w.a_cols[0])}
                                    & {(p, q) for q, p in found.items()}))
                if x is a:
                    return way
                back = way.flipped
                back.unique = True
                return back
    return None


def _paths(a: Table, b: Table, weak: bool = False, only=None, empty: bool = False
           ) -> tuple[list[list[Way]], int]:
    """(the shortest paths of two steps or more, how many there are), or
    the shortest that pass `only`. A step that returns no rows only if
    `empty`."""
    if a.db is not b.db:
        return [], 0

    def steps(t: Table) -> Iterator[Way]:
        for other, ways in _ways(t).items():
            if other != t.name and (weak or ways[0].rank != WEAK) and (
                    empty or not ways[0].nothing):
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
                any(w.nothing for w in p), len(_repeated(p)), max(w.rank for w in p),
                -sum(_fit(w.a, w.a_cols[0], w.b, w.b_cols[0]) for w in p),
                -_covered(p), sum(w.rank for w in p), [w.b.shown for w in p]))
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
    return f"at most {_n(rows['max'])} {name_} rows per value" if rows["mean"] is None else \
        (f"{_n(rows['mean'])} {name_} rows per value on average, {_n(rows['max'])} at most")


def _may(rows: dict) -> str:
    """They may be repeated, or they are."""
    return "may be" if rows["mean"] is None else "are"


def _repeats(w: Way) -> str:
    """What one step does to the rows of both sides."""
    a, b, (one, two) = w.a_rows, w.b_rows, _names([w])
    unless = " (if both columns compare text by one rule, which wasn't checked)" \
        if w.loose else ""
    if w.unique:
        key, of, other = (w.b_cols, w.b, one) if b else (w.a_cols, w.a, two)
        return (f"{' and '.join(of.col(c) for c in key)} together have no value twice in "
                f"{of.shown}, " + (
                    f"but whether one {other} row meets more than one wasn't measured"
                    if w.loose else
                    f"so one {other} row meets at most one {of.shown} row"))
    if not a or not b:
        return "Rows per value weren't measured, so check whether rows repeat"
    if a["max"] <= 1 and b["max"] <= 1:
        return ("No value twice in either table, but whether the join repeats rows "
                "wasn't measured" if w.loose else "One to one: no rows are repeated")
    for rows, many, few, per in ((b, two, one, a), (a, one, two, b)):
        if rows["max"] <= 1:
            return f"{many} rows {_may(per)} REPEATED: {_per(per, few)}{unless}. " + (
                f"Whether {few} rows repeat too wasn't measured" if w.loose else
                f"{few} rows aren't")
    return f"BOTH sides {_may(a if a['mean'] is None else b)} repeated: " \
        f"{_per(b, two)}; {_per(a, one)}{unless}"


def _said(t: Table, cols: list[str]) -> str:
    """What a share is of: every column of the link, since a pair can be
    missing where each of its two values is found."""
    return " and ".join(map(t.dot, cols)) + (" together" if len(cols) > 1 else "")


def _found(w: Way) -> str:
    if w.share is None or w.rank == SAME:
        return ""
    return (f"Values found on the other side: {_pct(w.share)} of "
            f"{_said(w.a, w.a_cols)}, {_pct(w.back)} of {_said(w.b, w.b_cols)}")


def _why(w: Way) -> str:
    """Where the step comes from."""
    if w.nothing:
        return (("Declared" if w.rank == DECLARED else "Measured")
                + f", but this join returns no rows: {w.nothing}")
    if w.rank == DECLARED:
        return "Declared by the database"
    if w.group:
        n = len(w.group["columns"])
        return (f"Measured: both columns hold the same {_n(w.group['distinct'])} values"
                + (f", as {n} columns do" if n > 2 else "")
                + ". That doesn't say the tables are meant to join")
    if w.rank == SHARED:
        return (f"Both point at {w.via}" if w.via else "Each pair points at one key") + \
            "; the two weren't compared with each other, so check how many rows match" + (
                ". They aren't of one type with it, so they may write one value in two "
                f"ways: if few match, join each to {w.via} instead" if w.mixed else "")
    if w.unsure:
        return (f"Linked on {w.via}. The columns here hold the same values as those, but "
                "maybe not all spelled alike ('a' and 'A', for example), and this join may "
                "tell spellings apart, so how many match wasn't measured")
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
        out.append(f"The same goes for {_some(w.others, BEST)}. The columns hold the same "
                   "values, but not always in the same row, so choose by what they mean")
    if link.get("not_measured"):
        out.append(f"Not measured ({_reason(link['not_measured'])})")
    if link.get("small_table"):
        out.append(f"{w.b.shown if link['to']['table'] == w.b.name else w.a.shown} has "
                   "under 20 rows, too few to prove a key")
    if link.get("counted_on_join") and not w.unsure:
        # Two spellings in one column, or two sides that compare differently: the
        # file doesn't say which, and the join itself may tell them apart.
        out.append("The join, or one of its columns by itself, calls values equal that are "
                   "written in different ways (such as 'a' and 'A', or '1' and '01')" + (
                       ", so the rows are those the join gives" if w.a_rows and w.b_rows else ""))
    if any(not c.isprintable() for t, cols in ((w.a, w.a_cols), (w.b, w.b_cols))
           for c in (t.bare, *cols)):
        out.append(UNPRINTABLE[0].upper() + UNPRINTABLE[1:])
    for t, cols in ((w.a, w.a_cols), (w.b, w.b_cols)):
        empty = {c: n for c in cols if (n := t.facts(c).get("nulls") or 0)}
        if empty:
            # Counted column by column: the empty rows of two may not be the same ones.
            out.append(("At least " if len(empty) > 1 else "")
                       + f"{_n(max(empty.values()))} of {_n(t.rows or 0)} {t.shown} rows have "
                       f"no {' or '.join(map(t.col, empty))} and never join")
    return out


def _reason(why: dict) -> str:
    return BY_CHOICE if why["reason"] == "too many" else \
        F.LIMITS.get(why["reason"], why["reason"])


# Running again doesn't change it.
BY_CHOICE = "only the likeliest few are looked at"


def _label(reason: str) -> str:
    return "Left out by choice" if reason == BY_CHOICE else "Not measured"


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
    if any(w.nothing for w in path):
        return "So this path returns no rows" if len(path) > 1 else ""
    if not more or any(not w.unique and not (w.a_rows and w.b_rows) for w in path):
        return ""
    exists = "or use EXISTS if you only check that a match exists"
    apart = [i for i, w in enumerate(path, 1) if (w.link or {}).get("counted_on_join")
             and not _one_rule(w.link)]
    # One row per join column can still meet several on the other side then.
    one_rule = "" if not apart else "First bring " + (
        "both columns" if len(path) == 1 else
        f"the columns of step{'s' * (len(apart) > 1)} {' and '.join(map(str, apart))}"
    ) + (" to one type and one text rule (with CAST or LOWER, for example): without "
         "that, rows can repeat even after aggregating. Then ")
    once = [n for i, n in enumerate(names) if i not in more]
    if not once:
        may = "can " if any(r["mean"] is None for w in path for r in (w.a_rows, w.b_rows)
                            if r) else ""
        said = f"So sums and counts {may}come out too high on both sides"
        each = f"aggregate {names[0]} and {names[-1]} to one row per join column"
    else:
        said = ("So don't" if any(w.loose for w in path) else
                f"So only {' and '.join(once)} rows still come out once each. Don't"
                ) + f" sum or count {' and '.join(names[i] for i in more)} rows after this join"
        each = "aggregate"
    return f"{said}. {one_rule}{each}, {exists}" if one_rule else \
        f"{said}: {each} first, {exists}"


def _reason_lines(w: Way, indent: str) -> list[str]:
    if w.nothing:
        return [f"{indent}{_why(w)}."]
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
                  if o.rank != WEAK and o.on() != w.on() and not o.nothing]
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


def _spelled(t: Table, key: list[str]) -> str:
    return " + ".join(t.col(c) for c in key)


def _where_filled(t: Table, key: list[str]) -> str:
    """What holds for a key with empty cells."""
    empty = t.empty(key)
    if any(n is None for _, n in empty):
        return "no value twice where filled; how many are empty isn't known"
    return "no value twice where filled; " + (
        f"{_n(empty[0][1])} of {_n(t.rows)} rows are empty" if len(key) == 1 else
        ", ".join(f"{t.col(c)} is empty in {_n(n)} of {_n(t.rows)} rows" for c, n in empty))


def _key_text(t: Table) -> str:
    keys = [k for k, _ in t.keys]
    whole = next((k for k in keys if not t.empty(k)), None)
    if whole:
        return f"one row per {_spelled(t, whole)}"
    return f"{_spelled(t, keys[0])}: {_where_filled(t, keys[0])}" if keys else ""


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
    named: bool = False           # ... with a whole word
    columns: dict[str, float] = field(default_factory=dict)
    values: dict[tuple, float] = field(default_factory=dict)  # (column, value)
    score: float = 0.0
    minor: float = 0.0            # ... of the small words
    exact: set[str] = field(default_factory=set)     # words found whole
    whole: set[str] = field(default_factory=set)     # columns with such a word

    def add(self, word: str, weight: float, whole: bool = True) -> None:
        self.words[word] = max(weight, self.words.get(word, 0.0))
        if whole:
            self.exact.add(word)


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


def _spelled_by(names: Iterable[str], asked: list[str]) -> dict[str, set[str]]:
    """{word: the run-together names it helps to spell}: `latepaycount` by
    the starts of `late` and `payment`. Two words at least, from the name's
    first letter on, over more than half of it."""
    starts: dict[str, list[str]] = {}
    for w in asked:
        if len(w) >= 3 and len(starts.setdefault(w[:3], [])) < 5:
            starts[w[:3]].append(w)
    out: dict[str, set[str]] = {}
    for name in names if starts else ():
        best: tuple[int, tuple[str, ...]] = (0, ())
        todo: list[tuple[int, tuple[str, ...]]] = [(0, ())]
        while todo:
            at, used = todo.pop()
            if len(used) > 1 and at >= 0.55 * len(name):
                best = max(best, (at, used))
            for w in starts.get(name[at:at + 3], ()) if len(used) < 4 else ():
                n = len(os.path.commonprefix((w, name[at:])))
                if w not in used and (at or n > 3 or n == len(w)):
                    todo.append((at + n, (*used, w)))
        for w in best[1]:
            out.setdefault(w, set()).add(name)
    return out


@dataclass
class Asked:
    words: list[tuple[str, str]]       # (word, as typed), each looked for
    small: set[str]                    # ... of them, whole names only
    minor: set[str]                    # ... of them, those that only break ties
    ignored: list[str]                 # as typed
    said: set[str]                     # every word of the question


def _question(facts: Facts, text: str) -> Asked:
    """The question's words. A small word (`in`, `show`) counts only when it
    is a whole table, column or value name here."""
    typed = re.findall(r"[^\W_]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2",
                                          text[:MAX_QUESTION]))
    pairs = dict((words(w)[0], w) for w in typed if words(w))
    small = {w for w, t in pairs.items() if t.lower() in _SMALL_WORDS}
    if small == set(pairs):
        small = set()
    whole = {w for w in small if any(
        words(n) == (w,) for t in facts.tables for n in (
            t.bare, *t.columns, *(v for c in t.columns for v in
                                  t.facts(c).get("values") or () if isinstance(v, str))))}
    # `OR` among other words is Oregon; `or` hardly ever is.
    shouted = all(t.isupper() for t in pairs.values())
    minor = {w for w in whole if shouted or len(w) < 2 or not pairs[w].isupper()}
    return Asked([(w, t) for w, t in pairs.items() if w not in small - whole], whole, minor,
                 [t for w, t in pairs.items() if w in small - whole], set(pairs))


def _hits(facts: Facts, question: Asked) -> list[Hit]:
    asked, small, said = question.words, question.small, question.said
    tables, weights = facts.tables, {}
    vocabulary = {w for t in tables for n in (t.bare, *t.columns) for w in words(n)}
    spelled = _spelled_by((v for v in vocabulary if len(v) > 6),
                          [w for w, _ in asked if w not in small])
    for word, _ in asked:
        if word in small:
            continue
        # `bathroom` and `bathcount`, `revenue` and `rev`: only when nothing
        # fits better.
        weights[word] = {v: 1.0 if v == word else 0.4 for v in vocabulary
                         if v == word or _part(word, v)
                         or v in spelled.get(word, ())} or {
            v: 0.2 for v in vocabulary if word[:4] == v[:4] and len(word[:4]) == 4
            or len(v) == 3 and word.startswith(v)}
    every = {w for w, _ in asked}
    looked = [(w, {w, typed.lower()}) for w, typed in asked]
    out = []
    for t in tables:
        hit, mine = Hit(t), words(t.bare)
        for word, known in weights.items():
            got = max((known.get(w, 0.0) for w in mine), default=0.0)
            if got:
                hit.name = True
                hit.named = hit.named or got == 1
                # The whole name, then a word of it, then a piece of a word.
                hit.add(word, 3 * got + (got == 1 and set(mine) <= said), got == 1)
        for word in small:
            if mine == (word,):
                hit.name = hit.named = True
                hit.add(word, 4.0)
        for column in t.columns:
            its = words(column)
            for word, known in weights.items():
                got = max((known.get(w, 0.0) for w in its), default=0.0)
                if got:
                    weight = got * (2.6 if set(its) <= said else 1.5)
                    hit.columns[column] = hit.columns.get(column, 0.0) + weight
                    hit.add(word, weight, got == 1)
                    if got == 1:
                        hit.whole.add(column)
            if len(its) == 1 and its[0] in small:
                hit.columns[column] = 2.6
                hit.whole.add(column)
                hit.add(its[0], 2.6)
        for column in t.columns:
            _value_hits(hit, column, t.facts(column).get("values") or (), looked, said,
                        small)
        if hit.words:
            out.append(hit)
    count = {w: sum(w in h.words for h in out) for w in every}
    for h in out:
        each = {w: s * math.log(1 + len(tables) / count[w]) for w, s in h.words.items()}
        h.score = sum(s for w, s in each.items() if w not in question.minor)
        h.minor = sum(s for w, s in each.items() if w in question.minor)
        if h.table.rows == 0:
            h.score *= 0.9
    return sorted(out, key=lambda h: (-round(h.score, 6), -round(h.minor, 6), h.table.name))


def _value_hits(hit: Hit, column: str, values, looked, said: set[str],
                small: set[str]) -> None:
    texts = [v for v in values if isinstance(v, str)]
    joined = "\n".join(texts).lower()
    near = [(w, forms) for w, forms in looked if any(f in joined for f in forms)
            or len(w) > 5 and w[:5] in joined]
    for v in texts if near else ():
        its = words(v)
        for word, _ in near:
            if word in small:
                if its == (word,):
                    hit.values[column, v] = 2.5
                    hit.add(word, 2.5)
                continue
            whole = word in its
            if whole or len(word) >= 5 and any(
                    len(i) >= 5 and (i.startswith(word) or word.startswith(i))
                    for i in its):
                weight = (2.5 if set(its) <= said else 1.0) * (1 if whole else 0.4)
                hit.values[column, v] = hit.values.get((column, v), 0.0) + weight
                hit.add(word, weight, whole)
    for v in values if len(texts) < len(values) else ():
        # A number of one or two digits is in half of all columns.
        if not isinstance(v, str) and str(v) in said and (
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


def _keys_in_common(a: Table, b: Table) -> str:
    """Of two tables whose keys are nearly the same: how nearly."""
    def ends(t: Table) -> list[tuple]:
        return [(key[0], t.db.end(t.name, key[0])) for key, _ in t.keys if len(key) == 1]
    if any(x == y for _, x in ends(a) for _, y in ends(b)):
        return f"the same key values as {b.shown}"
    best = None
    for w in _ways(a, {b.name}).get(b.name, ()):
        if None not in (w.share, w.back) and len(w.a_cols) == 1 and \
                w.a_cols[0] in [k for k, _ in ends(a)] and w.b_cols[0] in [k for k, _ in ends(b)]:
            best = max(best or (0, 0), (min(w.share, w.back), w.share))
    if best is None:            # each is like a third table's
        return f"many of the key values of {b.shown}"
    return f"the same key values as {b.shown}" if best[0] == 1 else \
        f"{_pct(best[1])} of its key values are in {b.shown} too"


def _likeness(a: Table, b: Table, common: set[str]) -> str:
    """Why two tables should be compared before one is chosen, or ""."""
    if a.db is b.db and any(b.name in c["tables"] for c in a.db.copies.get(a.name, ())):
        return "columns"
    mine, its = _bare_words(a.bare), _bare_words(b.bare)
    both = (mine & its) - common
    if both and len(mine & its) * 2 >= len(mine | its):
        return "names"
    return "key" if a.db is b.db and _own_keys(a) & _own_keys(b) else ""


def _akin(a: Table, b: Table, common: set[str]) -> bool:
    """Whether the names say that two tables with the same key values are
    about the same things: a word of the tables' names, or columns."""
    mine, its = ({c.lower() for c in t.columns} - {k.lower() for key, _ in t.keys
                                                   for k in key} for t in (a, b))
    return bool((_bare_words(a.bare) & _bare_words(b.bare)) - common) or \
        len(mine & its) * 2 >= min(len(mine), len(its)) > 0


# -- tables that may hold the same thing ------------------------------------------------

_KINDS = {"integer": "number", "boolean": "number", "timestamp": "date"}


def _likes(mine: dict, its: dict, weight: dict, least: float) -> tuple[float, float]:
    """(how much of two sets is in both, by weight: of either and of the
    smaller, halfway; the weight of what is). What says nothing when shared
    still counts as a difference, with `least`."""
    both = sum(weight[x] for x in mine if x in its)
    if not both:
        return 0.0, 0.0
    a, b, common = (sum(max(weight[x], least) for x in some)
                    for some in (mine, its, [x for x in mine if x in its]))
    return (both / (a + b - common) + both / min(a, b)) / 2, both


class _Alike:
    """For each table, those that share rare words of its name or many of its
    columns, or agree on several columns' values: candidates for holding the
    same thing. Only names, types and what was measured count; what a name
    means is left to the reader."""

    def __init__(self, tables: list[Table]) -> None:
        self.tables, self.found = tables, {}
        self.at = {id(t): n for n, t in enumerate(tables)}
        self.words = [dict.fromkeys(sorted(_bare_words(t.bare))) for t in tables]
        # {(name, kind): the name as spelled}
        self.columns = [{(c.lower(), _KINDS.get(spec["type"], spec["type"])): c
                         for c, spec in t.columns.items()} for t in tables]
        self.keys = [_own_keys(t) for t in tables]
        self.own = [{k[0].lower() for k, _ in t.keys if len(k) == 1} for t in tables]
        self.having: list[dict] = [{}, {}, {}]
        for having, each in zip(self.having, (self.words, self.columns, [
                {(id(t.db), k) for k in ks} for t, ks in zip(tables, self.keys)])):
            for n, some in enumerate(each):
                for x in some:
                    having.setdefault(x, []).append(n)
        half = max(len(tables), SMALL_SCHEMA) / 2

        def rare(at: list, half: float) -> float:
            """What sharing it says: 1 when only two tables have it, 0 from
            `half` on."""
            return max(0.0, math.log(half / max(len(at), 2)) / math.log(half / 2))
        half = max(len(tables), SMALL_SCHEMA) / 2
        self.word = {w: rare(at, half) for w, at in self.having[0].items()}
        self.column = {c: rare(at, min(half, MANY)) ** FADES
                       for c, at in self.having[1].items()}
        self.direct: dict[int, list] = {}
        self.agreed: dict[int, dict] = {}
        self.index = {(id(t.db), t.name): n for n, t in enumerate(tables)}
        # the groups of same values that a table has a column in
        self.groups: list[set[int]] = [set() for _ in tables]
        # what two tables' names say depends on their words only
        self.spelled = [tuple(w) for w in self.words]
        self.named: dict[tuple, float] = {}
        for db in dict.fromkeys(t.db for t in tables):
            for i, g in enumerate(db.doc["groups"]):
                for m in g["columns"]:
                    if (at := self.index.get((id(db), m["table"]))) is not None:
                        self.groups[at].add(i)

    @staticmethod
    def _under_from(ways: dict[str, list[Way]]) -> set[str]:
        return {name for name, each in ways.items() if any(
            w.rank in (DECLARED, MEASURED, LIFTED) and w.a_rows and w.b_rows
            and (w.a_rows["max"] > 1) != (w.b_rows["max"] > 1) for w in each)}

    def _under(self, n: int) -> set[str]:
        """The tables that one of its links ties many rows of to one row, or
        the other way round: orders and customers are two things."""
        return self._under_from(_ways(self.tables[n]))

    def _agree(self, n: int) -> dict[str, tuple[list[str], bool, float]]:
        """{another table: (the columns that match one there, whether one of
        them has no value twice in either table, the lowest share)}. Two
        columns match when `MATCHES` of one side's values are in the other.
        An id alone says that one points at the other, unless both have one
        row for it; an id, a name and an old code that all match, that both
        describe the same thing. Dates, flags and short lists match by
        accident."""
        if n not in self.agreed:
            self.agreed[n] = self._agree_from(self.tables[n], _ways(self.tables[n]))
        return self.agreed[n]

    @staticmethod
    def _agree_from(t: Table, ways: dict[str, list[Way]]
                    ) -> dict[str, tuple[list[str], bool, float]]:
        """`_agree`, for the tables of `ways` alone."""
        out = {}

        def says(x: Table, c: str) -> bool:
            return _KINDS.get(kind := x.columns[c]["type"], kind) != "date" and \
                (x.facts(c).get("distinct") or 0) > FEW_KINDS
        for name, each in ways.items():
            pairs = {(t.db.end(t.name, w.a_cols[0]), t.db.end(name, w.b_cols[0])): w
                     for w in each if len(w.a_cols) == 1 and not w.nothing
                     and max(w.share or 0, w.back or 0) >= MATCHES
                     and says(t, w.a_cols[0]) and says(w.b, w.b_cols[0])}
            # One column that fits two of the other's is one.
            side = min((0, 1), key=lambda i: len({p[i] for p in pairs}))
            cols = {p[side]: w for p, w in sorted(
                pairs.items(), key=lambda x: (x[1].order, x[1].on()), reverse=True)}
            if cols:
                out[name] = (
                    sorted({w.a_cols[0] for w in cols.values()},
                           key=list(t.columns).index),
                    any(w.a_rows and w.b_rows and w.a_rows["max"] == 1 == w.b_rows["max"]
                        for w in pairs.values()),
                    min(max(w.share or 0, w.back or 0) for w in cols.values()))
        return out

    def _parts(self, n: int, m: int, words: bool = True, columns: bool = True
               ) -> tuple[float, float, float, bool, bool]:
        """What the names, the columns and the keys say of two tables:
        (name, part, some, one database, a key in common). Without `words`
        or `columns`, they share none that weighs anything: those say 0."""
        name = 0.0
        if words:
            pair = (self.spelled[n], self.spelled[m])
            if pair not in self.named:
                self.named[pair] = _likes(self.words[n], self.words[m], self.word, 0.3)[0]
            name = self.named[pair]
        part = some = 0.0
        if columns:
            # A column that is the key of one only points at it.
            mine, its = ({c: 0 for c in self.columns[i] if c not in self.columns[j]
                          or (c[0] in self.own[i]) == (c[0] in self.own[j])}
                         for i, j in ((n, m), (m, n)))
            part, weight = _likes(mine, its, self.column, 0.05)
            # One column in common, or a few that many tables have, say little.
            part *= weight / (weight + ENOUGH) * (
                1 if sum(c in its for c in mine) > 1 else 0.5)
            some = min(1.0, part / 0.15)
        one_db = self.tables[n].db is self.tables[m].db
        key = one_db and bool(self.keys[n] & self.keys[m])
        return name, part, some, one_db, key

    def _score(self, n: int, m: int, under: set[str], agree: dict,
               parts: tuple | None = None) -> float:
        name, part, some, one_db, key = parts or self._parts(n, m)
        links, same_rows, _ = agree.get(self.tables[m].name, ((), False, 0)) \
            if one_db else ((), False, 0)
        links = len(links)
        # Fewer links say nothing alone: tables that each hold a part of one
        # thing, or a lookup and what uses it, have them too.
        said = max(name, some)
        by_name = 0.3 if not key and not same_rows and links < AGREE and \
            self.tables[m].name in under \
            else BY_NAME + (0.65 - BY_NAME) * some
        return 1 - (1 - by_name * name) * (1 - part) * (1 - 0.3 * some * key) * (
            1 - (min(0.8, AGREED + 0.1 * (links - AGREE)) if links >= AGREE else
                 TWO * said if links == 2 else 0)) * (1 - ONE_ROW * said * same_rows)

    @staticmethod
    def _most(parts: tuple, links: int) -> float:
        """The highest `_score` two tables can have when their columns agree
        on at most `links` ends: what `_score` says with each part of it at
        its most."""
        name, part, some, one_db, key = parts
        links = links if one_db else 0
        said = max(name, some)
        by_name = BY_NAME + (0.65 - BY_NAME) * some      # more than the 0.3
        return 1 - (1 - by_name * name) * (1 - part) * (1 - 0.3 * some * key) * (
            1 - (min(0.8, AGREED + 0.1 * (links - AGREE)) if links >= AGREE else
                 TWO * said if links == 2 else 0)) * (1 - ONE_ROW * said * (links > 0))

    def _linked(self, n: int) -> Counter:
        """{a table of its database: how many ways the links of its columns
        give to it}."""
        t, out = self.tables[n], Counter()
        db = t.db
        for column in t.columns:
            for link, side in db.at.get(db.end(t.name, column), ()):
                there = link["to" if side == "from" else "from"]
                out.update(m["table"] for m in db.members(
                    db.end(there["table"], there["columns"][0])))
        return out

    def _candidates(self, n: int) -> dict[int, tuple]:
        """{a table that may score: (what `_parts` says, at most how many
        ends their columns agree on)}. A table that has nothing weighing
        anything in common with this one, and can agree on fewer than
        `AGREE` ends, scores 0 in `_score`. The ends: one for each group of
        same values both have a column in, one for each way a link gives."""
        t = self.tables[n]
        db = t.db
        words = {m for w in self.words[n] if self.word[w] > 0 for m in self.having[0][w]}
        columns = {m for c in self.columns[n] if self.column[c] > 0
                   for m in self.having[1][c]}
        linked = self._linked(n)
        mine = {e for c in t.columns if isinstance(e := db.end(t.name, c), int)}

        def most(m: int) -> int:
            x = self.tables[m]
            return len(mine & self.groups[m]) + linked.get(x.name, 0) if x.db is db else 0
        some = words | columns
        if len(mine) + max(linked.values(), default=0) >= AGREE:
            near = {*linked, *(name for g in mine for name in db.in_group[g])}
            some |= {m for name in near if (m := self.index.get((id(db), name)))
                     is not None and most(m) >= AGREE}
        return {m: (self._parts(n, m, m in words, m in columns), most(m)) for m in some}

    def _near(self, n: int) -> list[int]:
        """Its near-copies."""
        t = self.tables[n]
        near = {name for c in t.db.copies.get(t.name, ()) for name in c["tables"]}
        return sorted(m for name in near if (m := self.index.get((id(t.db), name)))
                      is not None and m != n) if near else []

    def _direct(self, n: int) -> list[tuple[float, int]]:
        """[(minus its score, a table)], the likeliest first. Scored in the
        order of the most each can score, until no table left can be among
        them: the same as scoring every table that shares anything."""
        if n in self.direct:
            return self.direct[n]
        t, near = self.tables[n], set(self._near(n))
        found = self._candidates(n)
        order = sorted((-high, self.tables[m].name, m) for m, (parts, most) in found.items()
                       if m != n and m not in near
                       and (high := self._most(parts, most)) + 1e-6 >= LIKE)
        scored: list[tuple[float, str, int]] = []
        at, size = 0, 2 * MAX_LIKE
        while at < len(order):
            # What a table left must score to be kept: rounded, a score is
            # at most 1e-6 over the most it can be.
            bar = LIKE
            if scored:
                scored.sort()
                bar = max(bar, -LIKE_BEST * scored[0][0])
                if len(scored) >= MAX_LIKE:
                    bar = max(bar, -scored[MAX_LIKE - 1][0])
            if -order[at][0] + 1e-6 < bar:
                break                      # none left can be one of them
            some = order[at:at + size]
            at, size = at + len(some), size * 2
            ways = _ways(t, {name for _, name, _ in some})
            under, agree = self._under_from(ways), self._agree_from(t, ways)
            scored += [(-round(self._score(n, m, under, agree, found[m][0]), 6), name, m)
                       for _, name, m in some]
        scored.sort()
        self.direct[n] = [(score, m) for score, _, m in scored if -score >= max(
            LIKE, -LIKE_BEST * scored[0][0])][:MAX_LIKE]
        return self.direct[n]

    def of(self, t: Table) -> list[tuple[Table, Table | None]]:
        """[(a table, None)], the likeliest first, its near-copies left out.
        Then those that only resemble one of these, or a near-copy, as (a
        table, that one)."""
        n = self.at[id(t)]
        if n in self.found:
            return self.found[n]
        out = [(m, None) for _, m in self._direct(n)]
        near = self._near(n)
        known = {n, *near, *(m for m, _ in out)}
        left = []
        if len(out) < MAX_LIKE:
            under, agree = self._under(n), self._agree(n)
            seen = set(known)
            for via in [*near, *(m for m, _ in out)]:
                for m in [*self._near(via), *(m for _, m in self._direct(via))]:
                    if m not in seen:
                        seen.add(m)
                        score = self._score(n, m, under, agree)
                        if score >= LIKE_VIA and sum(
                                self.column[c] > 0 for c in self.columns[n]
                                if c in self.columns[m]) > 1:
                            left.append((-round(score, 6), self.tables[m].name, m, via))
        out += [(m, via) for _, _, m, via in sorted(left)]
        self.found[n] = [(self.tables[m], None if via is None else self.tables[via])
                         for m, via in out[:MAX_LIKE]]
        return self.found[n]

    def pairs(self) -> list[tuple[tuple, Table, Table, dict | None]]:
        """Every pair of tables that `table` lists one of under the other's
        look-alikes: near-copies and cut-down copies, then those that may hold
        the same thing (not those only like one of these: they are pairs of
        their own). [(the order, a table, the other, the near-copy or None)],
        the surest first."""
        found: dict[tuple, tuple] = {}

        def key(a: Table, b: Table) -> tuple:
            return tuple(sorted((a, b), key=_by_name))
        for db in dict.fromkeys(t.db for t in self.tables):
            mine = {t.name: t for t in db.tables if id(t) in self.at}
            for c in db.doc["near_copies"]:
                a, b = (mine.get(n) for n in c["tables"])
                if a and b:
                    found.setdefault(key(a, b), ((0, c["kind"] != F.NEAR_COPY,
                                                  -c.get("score", 0)), c))
        for n, t in enumerate(self.tables):
            for score, m in self._direct(n):
                pair = key(t, self.tables[m])
                if pair not in found or (1, score) < found[pair][0][:2]:
                    found[pair] = ((1, score, 0), None)
        return [(order, a, b, c) for (a, b), (order, c) in sorted(
            found.items(), key=lambda x: (x[1][0], _by_name(x[0][0]), _by_name(x[0][1])))]

    def agree(self, t: Table, other: Table) -> tuple[list[str], float]:
        """The columns of `t`, when several, that match one of the other's,
        unique there or not, and the lowest share."""
        n = self.at[id(t)]
        found = self.agreed[n] if n in self.agreed else \
            self._agree_from(t, _ways(t, {other.name})) if t.db is other.db else {}
        cols, _, least = found.get(other.name, ((), 0, 0)) \
            if t.db is other.db else ((), 0, 0)
        return ([t.col(c) for c in cols], least) if len(cols) > 1 else ([], 0)

    def telling(self, t: Table, other: Table) -> tuple[list[str], list[str]]:
        """(columns of `t` that `other` has too, those it hasn't, the rarest
        in the schema first), by name."""
        its = {c.lower() for c in other.columns}
        mine = self.columns[self.at[id(t)]]
        return ([c for c in t.columns if c.lower() in its], [c for _, _, c in sorted(
            (len(self.having[1][x]), at, c) for at, (x, c) in enumerate(mine.items())
            if c.lower() not in its)])


def _loose(v):
    """A value without what some databases leave out when they compare: case,
    accents, spaces at the end, a time of midnight."""
    if not isinstance(v, str):
        return v
    v = re.sub(r"(?<=\d)[ T]00:00(:00(\.0+)?)?$", "", v.rstrip())
    return "".join(c for c in unicodedata.normalize("NFKD", v.casefold())
                   if not unicodedata.combining(c))


def _unlike(t: Table, other: Table, shared: list[str]) -> list[str]:
    """How the values of two tables' shared columns differ: the first date
    column's range, and the list of values that differs most. Nothing that
    the database could call equal."""
    out, lists = [], []
    for c in shared:
        o = other.column(c)
        mine, its = t.facts(c), other.facts(o)
        kinds = {_KINDS.get(k, k) for k in (t.columns[c]["type"], other.columns[o]["type"])}
        if len(kinds) > 1:
            continue
        if not out and kinds == {"date"} and "min" in mine and "min" in its and any(
                _loose(mine[e]) != _loose(its[e]) for e in ("min", "max")):
            out.append(f"{t.col(c)} {_range(other, o)} there, {_range(t, c)} here")
        # A list of kinds, not of things: few values, each in many rows.
        if not isinstance(mine.get("min"), str) and all(0 < len(x.get("values") or ()) <= FEW_KINDS
               and len(x["values"]) * 2 <= (y.rows or 0) for x, y in ((mine, t), (its, other))):
            here, there = (  # texts and numbers have no common order
                [v for v in x["values"] if _loose(v) not in set(map(_loose, y["values"]))]
                for x, y in ((mine, its), (its, mine)))
            if here or there:
                every = len(here) + len(its["values"])
                lists.append((-(len(here) + len(there)) / every, c, here, there))
    if lists:
        _, c, here, there = min(lists, key=lambda x: x[:2])
        out.append(f"{t.col(c)} " + " and ".join(
            f"{_some([value(v, 20) for v in some], 3)} only {where}"
            for some, where in ((there, "there"), (here, "here")) if some))
    return out


MAY_BE_SAME = ("May hold the same thing (names, columns or values in common; not checked "
               "what they mean)")
MATCHING = '. "Match": at least that share of one side\'s values is in the other'


def _like_lines(facts: Facts, t: Table) -> list[list[str]]:
    """One line for each table that may hold the same thing as `t`. With
    more than a few of them shorter ones: how many columns match, not which,
    and not which ones only `t` has, the same ones again and again."""
    out, likes, title = [], facts.alike.of(t), MAY_BE_SAME
    few = len(likes) <= FEW_LIKE
    for x, via in likes:
        shared, here = facts.alike.telling(t, x)
        there = [x.col(c) for c in facts.alike.telling(x, t)[1]]
        agree, least = facts.alike.agree(t, x)
        its = f"{_n(len(shared))} of its {F._plural(len(x.columns), 'column')} here"
        match = f"{len(agree)} match ({_pct(least)}{'' if least == 1 else ' or more'})"
        if agree:
            title = MAY_BE_SAME + MATCHING
        if few:
            parts = [its, agree and f"{match}: {_some(agree, 3)}",
                     there and f"only there: {_some(there, 3)}",
                     here and f"only here: {_some([t.col(c) for c in here], 3)}"]
        else:
            parts = [its + (f", not {', '.join(there[:2])}" if there else "")
                     + (", ..." if there[2:] else ""), agree and match]
        size = ", ".join(filter(None, (_size(x), _key_text(x).replace("one row", "one", 1))))
        out.append(f"- {x.shown} ({size}): " + "; ".join(filter(None, (
            via and f"like {via.shown}", *parts, *_unlike(t, x, shared)))))
    return _listed(title, out) if out else []


def _hit_lines(h: Hit) -> list[str]:
    t = h.table
    head = [_size(t), _key_text(t), *_dates(t)]
    out = [f"{t.shown}: " + ", ".join(x for x in head if x)]
    parts = [("" if h.named else "part of the ") + "table name"] if h.name else []
    best = sorted(h.columns, key=lambda c: -h.columns[c])
    for said, some in (("", [c for c in best if c in h.whole]),
                       ("part of ", [c for c in best if c not in h.whole])):
        if some:
            parts.append(said + ("columns " if len(some) > 1 else "column ") + _some(
                [t.col(c) + (" (EMPTY in every row)" if t.rows and
                             t.facts(c).get("nulls") == t.rows else "")
                 for c in some], 5))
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
    question = _question(facts, text)
    asked = question.words
    if not asked:
        raise Unanswered("facts search needs a word to look for")
    hits, common = _hits(facts, question), _common_words(facts)
    blocks: list[list[str]] = []
    left, shown = list(hits), 0
    told = {id(h.table) for h in hits}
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
                block.append(f"  {_keys_in_common(t, first.table)}"
                             + (": about the same things, with other columns"
                                if _akin(first.table, t, common) else ""))
            rest = _copies_line(t, listed, {x.name: x for x in t.db.tables})
            if rest:
                block.append("  " + rest)
            # Those the words don't find: the reader can't know of them.
            more = [x for x, _ in facts.alike.of(t) if id(x) not in told] \
                if shown <= LIKES_FOR else []
            if more:
                told |= set(map(id, more[:3]))       # the rest is only counted
                block.append("  may hold the same thing: " + _some(
                    [f"{x.shown} ({_size(x)})" for x in more], 3))
            if len(close) > 1 and h in close:
                blocks[-1] += ["- " + block[0], *block[1:]]
            else:
                blocks.append(block)
    if left:
        blocks.append([f"{len(left):,} more tables match less well and aren't listed. Ask "
                       "again with a word that tells them apart."])
    missed = [typed.lower() for w, typed in asked if not any(w in h.words for h in hits)]
    if missed:
        blocks.append(_not_found(facts, missed, bool(hits)))
    partly = [typed.lower() for w, typed in asked if any(w in h.words for h in hits)
              and not any(w in h.exact for h in hits)]
    if partly:
        blocks.append([f"Found only as a part of a name: {', '.join(partly)}."])
    if facts.no_values and not missed:
        blocks.append([_only_names(facts)])
    if question.ignored:
        blocks.append([f"Ignored: {', '.join(question.ignored)} (small words that are no "
                       "whole table, column" + (" name here; values aren't shown"
                                                if facts.no_values else " or value name here")
                       + ")."])
    return blocks


def _only_names(facts: Facts) -> str:
    return f"Only names were searched: {facts.no_values}."


def _not_found(facts: Facts, missed: list[str], some: bool) -> list[str]:
    said = ", ".join(_escape(m) for m in missed)
    out = [f"Nothing matches {said}." if some else f"Nothing matched: {said}."]
    if facts.no_values:
        out.append(_only_names(facts))
    else:
        out.append("A value can only be found when its column has at most "
                   f"{F.MAX_VALUES} different values and isn't personal or long text.")
        tables = [x for db in facts.databases for x in _unmeasured(db)]
        columns = [t.dot(c) for t in facts.tables for c in t.columns
                   if "not_measured" in t.facts(c)]
        if tables or columns:
            out.append("The values of these weren't measured: "
                       + ", ".join([*tables, *([_some(columns, 6)] if columns else [])])
                       + ".")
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
    line = _measured_line(t, name, chars)
    said = []
    if name in t.dbt.get("not_null", ()):
        said.append("not null by a dbt test")
    if name in t.dbt.get("values", {}):
        listed = [value(v) for v in t.dbt["values"][name][:20]]
        more = len(t.dbt["values"][name]) - len(listed)
        said.append("allowed by a dbt test: " + (", ".join(listed) or "none")
                    + (f" and {more:,} more" if more > 0 else ""))
    return line + "".join(f"; {x}" for x in said)


def _measured_line(t: Table, name: str, chars: int = LIST_CHARS) -> str:
    spec, got = t.columns[name], t.facts(name)
    out = [_native(spec)]
    if not name.isprintable():
        out.append(UNPRINTABLE)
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
    if _opaque(t, name):
        out.append("never compared with another column")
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
        out[-1] += f": every whole number from {got['values'][0]} to {got['values'][-1]}"
    elif "values" in got:
        listed, used = [], 0
        if _ends(got) and chars == LIST_CHARS and distinct > 12:
            chars //= 4                     # the first and the last say the rest
            out[-1] += ", {} to {}".format(*map(value, _ends(got)))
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


GOES_ON = "(quoted text goes on) "


def _native(spec: dict) -> str:
    """A column's type. SQLite takes any text for one."""
    native = spec["native"] or spec["type"]
    return native if len(native) <= 40 and re.fullmatch(
        r"\w+( \w+){0,3} ?(\([\d, ]*\))?( \w+){0,2}", native, re.A) else value(native)


def _wrapped(line: str, indent: str = "    ", width: int = 1_500) -> list[str]:
    """A very long line in pieces a page can hold, the later ones indented.
    Cut between two things, never inside quotes, where what follows would
    read as TrueQuery's own words. Only a single quoted text longer than
    `width` is cut inside, and what follows is marked."""
    out, start, mark, quote, at = [], 0, "", "", -1
    for i, c in enumerate(line):
        inside = quote or (i and c in "'\"`" and line[i - 1] == c)   # `''` is one quote
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"`" and not (i and line[i - 1].isalpha()):   # not `isn't`
            quote = c
        elif c == " " and line[i - 1] == ",":
            at = i
        if i - start + len(mark) < width:
            continue
        cut = at if at > start else i
        out.append(mark + line[start:cut])
        mark = indent + (GOES_ON if at <= start and inside else "")
        start, at = cut + (at > start), -1
    return [*out, mark + line[start:]]


def _join_line(w: Way) -> str:
    """A link in the list of `table NAME`; `w.a` is that table."""
    left = ", ".join(w.a.col(c) for c in w.a_cols)
    right = ", ".join(w.b.dot(c) for c in w.b_cols)
    a, b = w.a_rows, w.b_rows
    on = f"{right} = {left}" if w.turned else f"{left} = {right}"
    if w.nothing:
        return f"{on}: returns no rows ({w.nothing}); " + (
            "declared" if w.rank == DECLARED else "measured")
    if not a or not b:
        what = "rows per value not measured"
    elif b["max"] <= 1:
        what = "one to one" if a["max"] <= 1 else \
            f"one {w.b.shown} row for up to {_n(a['max'])} rows here" + (
                "" if a["mean"] is None else f" ({_n(a['mean'])} on average)")
    else:
        what = (f"{'may REPEAT' if b['mean'] is None else 'REPEATS'} the rows here: "
                + _per(b, w.b.shown))
    source = "declared" if w.rank == DECLARED else {
        "values": "by the values alone", "part of the name": "by a part of the name"
    }.get(((w.link or {}).get("why") or [""])[0], "")
    if w.rank == LIFTED:
        source = f"linked on {w.via}, same values but maybe spelled in another way" \
            if w.unsure else f"measured on {w.via}, same values"
    share = "" if w.share is None else \
        f"matched: {_pct(w.share)} of the values here, {_pct(w.back)} of theirs"
    notes = [f"the same for {len(w.others)} more pairs"] if w.others else []
    w = replace(w, others=[])
    notes += [n for n in _notes(w) if " never join" not in n]
    return f"{on}: " + "; ".join(x for x in (what, share, source, *notes) if x)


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
    left = F.links_left(db.doc)
    if links and left:
        out.append(f"Links: {left}.")
    by: dict[tuple, list] = {}
    for m in db.doc["not_checked"]:
        if m.get("table") == t.name and not (m["reason"] in F.LIMITS and "count" in m
                                             and links):
            by.setdefault((m["what"], _reason(m)), []).append(m)
    for (what, reason), each in by.items():
        cols = list(dict.fromkeys(t.col(c) for m in each for c in m.get("columns") or ()))
        n = sum(m.get("count", 1) for m in each)
        out.append(f"{_label(reason)}: {n:,} {what}" if n > 1 else
                   f"{_label(reason)}: {what}")
        out[-1] += (f" of {_some(cols, 6)}" if cols else "") + f" ({reason})."
    return out


_OF_LINKS = ("columns", "links", "link", "groups", "two-column keys")


def _uncompared(db: Database) -> set[tuple[str, str | None]]:
    """(table, column) of every column with a pair that wasn't compared."""
    out = {(m.get("table"), c) for m in db.doc["not_checked"]
           if m["what"] in ("columns", "links", "link") for c in m.get("columns") or ()}
    return out | {(t.name, c) for t in db.tables for c in t.columns
                  if "not_measured" in t.facts(c)}


def _never(t: Table, column: str) -> str:
    """Its type, when the column has values and the build compares none of
    that kind with another column's, else ""."""
    spec, got = t.columns[column], t.facts(column)
    if not got or "not_measured" in got or got.get("nulls") == t.rows:
        return ""
    text = "max_length" in got
    if "distinct" in got and spec["type"] not in ("boolean", "timestamp") \
            and got.get("whole", True) and not (text and got["max_length"] > MAX_KEY_LENGTH):
        return ""
    return _native(spec) + (" with long texts" if text else "")


def _opaque(t: Table, column: str) -> bool:
    """Whether the facts don't even say how many values it has: bytes, JSON."""
    return bool(_never(t, column)) and "distinct" not in t.facts(column)


def _never_compared(db: Database, tables: Iterable[Table]) -> list[str]:
    """One line on the columns no pair was looked for with, those a join may
    well be on first. A path may lead through other tables, so theirs are
    counted."""
    some = list(dict.fromkeys(tables))
    cols = [(not _opaque(t, c), not idish(c), n, f"{t.dot(c)} ({why})") for n, t in enumerate(some)
            for c in t.columns if (why := _never(t, c))]
    more = sum(_opaque(t, c) for t in db.tables if t not in some for c in t.columns)
    said = [_some([c[-1] for c in sorted(cols, key=lambda c: c[:3])], MAX_SAME)] if cols else []
    if more:
        said.append(f"{F._plural(more, 'column')} of other tables")
    return [f"Never compared, because of the type or length: {'; '.join(said)}."] if said else []


def _gaps(db: Database, told: Iterable[Table] = ()) -> list[str]:
    """What wasn't measured anywhere in the database that could hide a
    link, `told` (tables already spoken of) left out."""
    out = [f"Not measured: {', '.join(each)}." for each in (_unmeasured(db, told),) if each]
    empty = [t.shown for t in db.tables if t.rows == 0 and t not in told]
    if empty:
        out.append(f"No rows, so no values to find a link by: {_some(empty, 8)}.")
    by: dict[tuple, list[str]] = {}
    for m in db.doc["not_checked"]:
        if m["what"] in _OF_LINKS and not (m["reason"] in F.LIMITS and "count" in m):
            t = next((t for t in db.tables if t.name == m.get("table")), None)
            if t is None or t not in told:
                by.setdefault((m["what"], _reason(m)), []).extend(
                    [t.dot(c) for c in m.get("columns") or ()] or [t.shown] if t else
                    [f"{m.get('count', 1):,}"])
    out += [f"{_label(reason)}: {what} of {_some(list(dict.fromkeys(of)), 6)} ({reason})."
            for (what, reason), of in by.items()]
    columns = [t.dot(c) for t in db.tables if t not in told for c in t.columns
               if "not_measured" in t.facts(c)]
    if columns:
        out.append(f"Not measured: {_some(columns, 6)}.")
    return out


def _unmeasured(db: Database, told: Iterable[Table] = ()) -> list[str]:
    """The tables without facts, by why, in words."""
    by: dict[str, list[str]] = {}
    for t in db.tables:
        if not t.measured and t not in told:
            by.setdefault("a view" if t.entry["type"] == "view" else _reason(
                t.entry["not_measured"]) if "not_measured" in t.entry else
                "no reason known", []).append(t.shown)
    return [f"{_some(names, 8)} ({why if len(names) == 1 else why.replace('a view', 'views')})"
            for why, names in by.items()]


def _more_text(db: Database, told: Iterable[Table]) -> str:
    """The same as one sentence, for an answer that found something."""
    tables = [t for t in db.tables if not t.measured and t not in told]
    views = sum(t.entry["type"] == "view" for t in tables)
    columns = _uncompared(db)
    parts = [F._plural(n, word) for n, word in (
        (len(tables) - views, "table"), (views, "view"), (len(columns), "column")) if n]
    if F.links_left(db.doc):
        parts.append("links still to look for")
    return f"There may be more: not everything was measured ({', '.join(parts)})." \
        if parts else ""


def _ends(got: dict) -> tuple | None:
    """The first and the last value, where the facts keep them: of dates,
    and of numbers with a list (`measure` sorts it)."""
    listed = got.get("values") or [None]
    return (got["min"], got["max"]) if "min" in got else (listed[0], listed[-1]) \
        if all(type(v) in (int, float) for v in listed) else None


def _empty(t: Table, column: str) -> bool:
    """No value in any row."""
    return t.rows == 0 or bool(t.rows) and t.facts(column).get("nulls") == t.rows


def _range(t: Table, column: str) -> str:
    """A date column's."""
    got = t.facts(column)
    return f"{value(got['min'])} to {value(got['max'])}"


def _alone(t: Table, column: str) -> bool:
    """No value twice, empty cells aside."""
    got = t.facts(column)
    return bool(got.get("distinct")) and got["distinct"] == \
        (t.rows or 0) - (got.get("nulls") or 0)


def _row_numbers(t: Table, said: dict) -> list[tuple[Table, str]]:
    """The columns a `cant_tell` entry fits by name, nearest in number
    first, or [] when the facts don't say surely which they are."""
    mine, name_, out = t.facts(said["column"]), core(said["column"]), []
    for k in t.db.tables:
        for column in k.columns if k is not t else ():
            its, its_name = k.facts(column), core(column)
            if not its_name or name_[-len(its_name):] != its_name or \
                    not _alone(k, column) or its["distinct"] < mine.get("distinct", 0):
                continue
            out.append((its["distinct"], k.shown, column, k))
    return [(k, c) for _, _, c, k in sorted(out, key=lambda f: f[:3])] \
        if len(out) == said["keys_that_fit"] else []


def _cant_tell(t: Table, only: str | None = None) -> list[str]:
    """What can't be told of `t`'s columns, or of `only` one."""
    out = []
    for c in (c for c in t.db.doc["cant_tell"] if c["table"] == t.name):
        column, n = c["column"], c["keys_that_fit"]
        if only not in (None, column):
            continue
        if c["why"] == F.ROW_NUMBERS:
            fits = [k.dot(key) for k, key in _row_numbers(t, c)]
            out.append(
                f"- {t.dot(column)} fits "
                + (_some(fits, 3) if fits else f"{F._plural(n, 'column')} elsewhere")
                + f" by name. But the numbers {'there' if n == 1 else 'in those'} only count "
                "rows (like 1, 2, 3 or 10, 20, 30), so the values would fit with or without a "
                "link. Joining on it is a guess: check first that both columns mean the same"
                + (f". It has no value twice here either, so it may only number the rows of "
                   f"{t.shown}" if _alone(t, column) else ""))
            continue
        out.append(f"- {t.dot(column)} may point at another table's key. Its values fit "
                   f"{F._plural(n, 'key')}, and nothing says which")
    return out


def _guesses(a: Table, b: Table) -> list[str]:
    """Joins of `a` and `b` that only a name speaks for, from a column with
    repeated values to one that numbers its rows."""
    return [f"{t.dot(c['column'])} = {k.dot(key)}" for t, other in ((a, b), (b, a))
            for c in t.db.doc["cant_tell"]
            if c["table"] == t.name and c["why"] == F.ROW_NUMBERS
            and not _alone(t, c["column"])
            for k, key in _row_numbers(t, c) if k is other]


def _uncounted(db: Database) -> str:
    """The number columns the facts count without naming them."""
    n = db.doc["cant_tell_more"]
    return f"{F._plural(n, 'more number column')} that may point at a key " \
        f"{'is' if n == 1 else 'are'} only counted in the facts, not named." if n else ""


def _unlooked(db: Database) -> str:
    n = db.doc["link_candidates_more"]
    return f"{F._plural(n, 'more pair')} of columns that may have something " \
        f"to {'it' if n == 1 else 'them'}, but less than a link takes, " \
        f"{'was' if n == 1 else 'were'} only counted ({BY_CHOICE})." if n else ""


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
            return [[*_one_column(t, t.column(column)), *_no_values(facts, t)]
                    for t in owners]
        raise Unanswered(_no_such_table(facts, name))
    if len(found) > 1:
        return [_several(found)]
    [t] = found
    by_name = {x.name: x for x in t.db.tables}
    at = f", measured {t.measured['at'][:16].replace('T', ' ')} UTC" if t.measured else ""
    head = [f"{t.shown}: {_size(t)}, {F._plural(len(t.columns), 'column')}{at}"]
    spelled = [(_spelled(t, k), declared) for k, declared in t.keys if not t.empty(k)]
    for title, which in (("declared", True), ("measured: no value twice, but the database "
                                              "doesn't enforce it", False)):
        mine = [k for k, declared in spelled if declared is which]
        if mine:
            head.append(f"One row per {_some(mine[:1], 1)} ({title})"
                        + (f". Also unique: {_some(mine[1:], 5)}" if mine[1:] else ""))
    head += [f"{_spelled(t, k)} ({'declared' if declared else 'measured'}): "
             + _where_filled(t, k) for k, declared in t.keys if t.empty(k)]
    if t.measured and not t.keys:
        head.append("No key: no column (or pair tried) is unique"
                    + (", or too few rows to tell" if (t.rows or 0) < FEW_ROWS else ""))
    head += _dbt_lines(t)
    blocks = [head]
    missing = _missing_lines(t, links=True)
    if missing:
        blocks.append(missing)
    alike = [line for c in t.db.copies.get(t.name, ())
             for line in _copy_lines(t, c, by_name)]
    if alike:
        blocks += _listed("Look-alikes", alike)
    blocks += _like_lines(facts, t)
    joins = _joins(t)
    for title, kept in (
            ("Joins", [w for w in joins if w.rank in (DECLARED, MEASURED)]),
            ("More joins, through columns that hold the same values",
             [w for w in joins if w.rank == LIFTED])):
        kept.sort(key=lambda w: (w.rank, (w.b_rows or {}).get("max", 2) > 1,
                                 w.a_cols, w.b.shown))
        if kept:
            blocks += _listed(title, ["- " + _join_line(w) for w in kept])
    # The pair as compared says it for the other tables with the same values.
    under = []
    below = list({w.on(): w for w in _candidates(t) if (
        w.b.name, w.b_cols[0]) in {(w.link[e]["table"], w.link[e]["columns"][0])
                                   for e in ("from", "to")}}.values())
    if below:
        under = _listed(BELOW, [_below_line(w) for w in below[:BEST]] + (
            [f"- {len(below) - BEST} more: " + _some([w.on() for w in below[BEST:]], 5)]
            if below[BEST:] else []))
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
        gaps = _gaps(t.db, [t]) + _never_compared(t.db, [t])
        blocks.append(["No links found to or from this table."
                       + (" That doesn't mean there are none, because not everything was "
                          "compared:" if gaps else " That doesn't mean there are none: see "
                          "what wasn't measured above." if missing else ""), *gaps,
                       *filter(None, [_uncounted(t.db), _unlooked(t.db)])])
    blocks += under
    if said := _no_values(facts, t):
        blocks.append(said)
    columns = [x for c in t.columns
               for x in _wrapped("  " + _column_line(t, c))]
    return [*blocks, *_listed("Columns", columns)]


def _reached(t: Table) -> set[str]:
    """The tables a link of one of its columns reaches, itself too: those
    `_joins` can list."""
    db, out = t.db, {t.name}
    for link, side in db.wide.get(t.name, ()):
        out.add(link["to" if side == "from" else "from"]["table"])
    for column in t.columns:
        for link, side in db.at.get(db.end(t.name, column), ()):
            there = link["to" if side == "from" else "from"]
            out.update(m["table"] for m in db.members(
                db.end(there["table"], there["columns"][0])))
    return out


def _joins(t: Table, quick: bool = False) -> list[Way]:
    """Every one-step way from the table, to itself too, but columns that
    only hold the same values: `table` lists those of some ranks as joins.
    `quick`: worked out for the tables a link reaches only, not kept."""
    ways = _ways(t, _reached(t) if quick else None)
    return [w for name_, each in ways.items() for w in each if w.rank != SAME
            and name_ != t.name] + ways.get(t.name, [])


def _no_values(facts: Facts, t: Table) -> list[str]:
    return [f"Values: {facts.no_values}."] if facts.no_values and t.measured else []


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


def _candidates(t: Table) -> list[Way]:
    """The pairs of columns with something to them that are not counted as
    links, from this table's side, best first. A column that holds the same
    values as the one compared counts as that one, but how many rows it has
    for those in both isn't known, unless it has no value twice."""
    db, out = t.db, []
    by_name = {x.name: x for x in db.tables}
    for link in db.doc["link_candidates"]:
        for side, other in (("from", "to"), ("to", "from")):
            here, there = (link[e] for e in (side, other))
            share, back = _numbers(link, side)[2:]
            for m in db.members(db.end(here["table"], here["columns"][0])):
                if m["table"] != t.name:
                    continue
                for o in db.members(db.end(there["table"], there["columns"][0])):
                    if o["table"] not in by_name or o["table"] == t.name:
                        continue
                    at = [(x["table"], x["column"]) == (e["table"], e["columns"][0])
                          for x, e in ((m, here), (o, there))]
                    if not _holds_for(db, link, *((x["table"], x["column"]) for x in (m, o))):
                        continue
                    out.append(Way(
                        t, by_name[o["table"]], [m["column"]], [o["column"]],
                        MEASURED if all(at) else LIFTED, link,
                        *(rows if rows and rows["mean"] is not None else None for rows in (
                            _stand_in(db, link, side, m["table"], m["column"], None),
                            _stand_in(db, link, other, o["table"], o["column"], None))),
                        share, back,
                        via="" if all(at) else " = ".join(
                            by_name[e["table"]].dot(e["columns"][0]) for e in (here, there)),
                        turned=side == "to"))
    return sorted(out, key=lambda w: (w.rank, w.order))


def _bar(link: dict) -> str:
    """Why the pair was looked at, and what a link would take."""
    why, to_key = link["why"][0], link["kind"] != "no key"
    said, need = {"values": ("the names say nothing", VALUES_SHARE),
                  "part of the name": ("the names fit in part", VALUES_SHARE)}.get(
        why, ("the names fit", NAMED_SHARE if to_key else OVERLAP))
    share, back = (link["measured"][k] for k in ("share", "share_back"))
    if (share if to_key else max(share, back)) < need:
        return f"{said}; a link needs {_pct(need)}"
    if why == "part of the name" and back < PART_COVERS:
        return f"{said}; a link needs {_pct(PART_COVERS)} of the key's values too"
    return f"{said}; enough for a link, but not counted as one"


BELOW = "Not counted as links, so check that the columns mean the same"


def _below_line(w: Way, named: bool = False) -> str:
    """One pair that is no link, in numbers only: what a join on it does is for
    when the reader has judged it to be one. `named`: the two tables by name,
    else the one asked about is "here"."""
    a, b = (f"in {w.a.shown}", f"in {w.b.shown}") if named else ("here", "there")
    rows = [f"{_n(r['mean'])} {where}" + (f" (at most {_n(r['max'])})" if r["max"] > 1 else "")
            for r, where in ((w.a_rows, a), (w.b_rows, b)) if r]
    return f"- {w.on()}: " + "; ".join(filter(None, (
        f"{_pct(w.share)} of the values {a} match, {_pct(w.back)} of those {b}",
        rows and "rows per value in both: " + ", ".join(rows),
        _bar(w.link), w.via and f"measured on {w.via}, which hold the same values")))


def _listed(title: str, lines: list[str]) -> list[list[str]]:
    """A list that may be cut between any two lines by a page."""
    return [[title + ":", lines[0]], *([line] for line in lines[1:])]


def _one_column(t: Table, column: str) -> list[str]:
    """Everything about one column: the whole list of values."""
    out = [f"{t.shown}: {_size(t)}",
           *_wrapped(_column_line(t, column, 10 ** 6), "  ")]
    ways = [w for each in _ways(t).values() for w in each
            if column in w.a_cols and w.rank != SAME]
    return out + ["- " + _join_line(w) for w in ways[:20]] + _cant_tell(t, column)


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


# -- the map: every table once, look-alikes grouped ------------------------------------------

def _by_name(t: Table) -> tuple:
    return (t.name.casefold(), t.name)


def _short(name: str, chars: int = NAME_CHARS) -> str:
    """A name a page can hold: a long one keeps its start and its end."""
    return name if len(name) <= chars else name[:chars - 21] + "…" + name[-20:]


def _map_key(t: Table) -> str:
    keys = [k for k, _ in t.keys]
    whole = next((k for k in keys if not t.empty(k)), None)
    if whole or keys:
        key = whole or keys[0]
        more = len(key) - MAP_COLUMNS
        cols = " + ".join(_short(t.col(c), 40) for c in key[:MAP_COLUMNS]) + (
            " + " + F._plural(more, "more column") if more > 0 else "")
        return f"one row per {cols}" if whole else f"{cols} unique where filled"
    if not t.measured:
        return ""
    return "too few rows to look for a key" if (t.rows or 0) < FEW_ROWS else "no key"


def _map_line(t: Table, key: bool = True) -> str:
    """Rows, columns, the key and how many links: names and counts only."""
    links = len([w for w in _joins(t, quick=True) if w.rank in (DECLARED, MEASURED, LIFTED)])
    return f"{_short(t.shown)}: " + ", ".join(filter(None, (
        _size(t), F._plural(len(t.columns), "column"), key and _map_key(t),
        t.measured and ("no links" if not links else F._plural(links, "link")))))


def _map_groups(facts: Facts) -> list[tuple[list[tuple[Table, Table | None, dict | None]],
                                             list[Table], bool]]:
    """The groups, each [(a table, the one it was put beside, their
    near-copy)] with the first table alone first, the tables like one of
    them that a full group left out, and whether not every two of them are
    a pair. The surest pairs join first; a pair that would make a group of
    more than `MAP_GROUP` doesn't."""
    tables = facts.tables
    at = {id(t): n for n, t in enumerate(tables)}
    root, members = list(range(len(tables))), [[n] for n in range(len(tables))]

    def find(n: int) -> int:
        while root[n] != n:
            root[n] = root[root[n]]
            n = root[n]
        return n
    pairs, left = facts.alike.pairs(), []
    for _, a, b, _ in pairs:
        x, y = sorted((find(at[id(a)]), find(at[id(b)])))
        if x == y:
            continue
        if len(members[x]) + len(members[y]) > MAP_GROUP:
            left.append((a, b))
            continue
        root[y] = x
        members[x] += members[y]
        members[y] = []
    inside: dict[int, list] = {}         # by group: its pairs, the surest first
    for _, a, b, c in pairs:
        if (x := find(at[id(a)])) == find(at[id(b)]):
            inside.setdefault(x, []).append((a, b, c))
    outside: dict[int, dict] = {}        # by group: those like one of it
    for a, b in left:
        for x, y in ((a, b), (b, a)):
            if (g := find(at[id(y)])) != find(at[id(x)]):
                outside.setdefault(g, {})[id(x)] = x
    out = []
    for some in (m for m in members if len(m) > 1):
        inside_ = inside[find(some[0])]
        first = min((tables[n] for n in some), key=_by_name)
        listed, done = [(first, None, None)], {id(first)}
        while len(listed) < len(some):      # the surest pair to one listed already
            a, b, c = next((a, b, c) for a, b, c in inside_
                           if (id(a) in done) != (id(b) in done))
            new, old = (b, a) if id(a) in done else (a, b)
            listed.append((new, old, c))
            done.add(id(new))
        also = sorted(outside.get(find(some[0]), {}).values(), key=_by_name)
        out.append((listed, also, len(inside_) < len(some) * (len(some) - 1) // 2))
    return sorted(out, key=lambda g: _by_name(g[0][0][0]))


def _copy_text(t: Table, other: Table, c: dict, names: int) -> str:
    i = c["tables"].index(t.name)
    there = _short(other.shown)
    out = [f"cut-down copy of {there} (most of its columns are there)" if
           c["kind"] == F.CUT_DOWN and i == 0 else
           f"{there} is a cut-down copy of it (most of its columns are here)"
           if c["kind"] == F.CUT_DOWN else f"near-copy of {there}"]
    if names < 0:
        return out[0]
    out[0] += ": " + F._plural(len(c["columns"]), "column") + " the same"
    for x, cols, where in ((t, c["only_in"][i], "here"), (other, c["only_in"][1 - i], "there")):
        if cols:
            out.append(f"only {where}: " + (_some([_short(x.col(n), 40) for n in cols], names)
                                            if names else F._plural(len(cols), "column")))
    if c.get("key"):
        key = " + ".join(_short(t.col(k), 40) for k in c["key"]["columns"])
        mine, its = c["key"]["share"][i], c["key"]["share"][1 - i]
        out.append(f"{key}: " + ("no value is in both" if not (mine or its) else
                                 f"{_pct(mine)} of the values here are in {there}, "
                                 f"{_pct(its)} back"))
    return "; ".join(out)


def _like_text(facts: Facts, t: Table, other: Table, names: int) -> str:
    there = _short(other.shown)
    if names < 0:
        return f"may hold the same thing as {there}"
    shared, here = facts.alike.telling(t, other)
    only = facts.alike.telling(other, t)[1]
    agree, least = facts.alike.agree(t, other)
    out = [f"may hold the same thing as {there}: " + (
        f"{F._plural(len(shared), 'column')} in both" if shared else "no column in both")]
    if agree:
        out.append(f"{len(agree)} columns match ({_pct(least)}{'' if least == 1 else ' or more'}"
                   " of the values of one are in the other)")
    for x, cols, where in ((t, here, "here"), (other, only, "there")):
        if cols:
            out.append(f"only {where}: " + (_some([_short(x.col(n), 40) for n in cols], names)
                                            if names else F._plural(len(cols), "column")))
    if t.db is other.db and _own_keys(t) & _own_keys(other):
        out.append(_short(_keys_in_common(t, other), 160))
    return "; ".join(out)


def _left_out(db: Database) -> int:
    """Near-copy pairs the build found but didn't keep: it keeps
    `COPIES_PER_TABLE` for each table."""
    return sum(x.get("count") or 0 for x in db.doc["not_checked"]
               if x.get("what") == "near-copies")


def _not_kept(group: list, names: int) -> str:
    """For the tables of a group that have as many near-copies as the build
    keeps, when it left some out: that they may have more."""
    full = [t for t, _, _ in group
            if len(t.db.copies.get(t.name, ())) >= COPIES_PER_TABLE and _left_out(t.db)]
    if not full:
        return ""
    if len(full) == len(group) > 1:
        return (f"  More near-copies may exist: each table here has the {COPIES_PER_TABLE} "
                "the build keeps.")
    if names < 0:
        return (f"  More near-copies may exist: {F._plural(len(full), 'table')} here "
                f"{'has' if len(full) == 1 else 'have'} the {COPIES_PER_TABLE} the build keeps.")
    return ("  More near-copies may exist: " + _some([_short(t.shown) for t in full], 3)
            + f" {'has' if len(full) == 1 else 'have'} the {COPIES_PER_TABLE} the build "
              "keeps for a table.")


def _group_block(facts: Facts, n: int, of: int, group: list, also: list[Table],
                 number: dict, room: int, chain: bool = False) -> list[str]:
    """A group as one block that a page can hold: the column names left out
    first, then the keys and the differences but their kind. `chain`: not
    every two of them look alike, only each one and the one it is beside."""
    alike = ", each like one listed above it" if chain else " that look alike"
    for names in (MAP_COLUMNS, 0, -1):
        out = [f"Group {n} of {of}: {len(group)} tables{alike}. Compare them before "
               "you choose:"]
        for t, like, c in group:
            out.append("  - " + _map_line(t, key=names >= 0))
            if like is not None:
                out.append("    " + (_copy_text(t, like, c, names) if c else
                                     _like_text(facts, t, like, names)))
        if also:
            where = [_short(x.shown) + (f" (group {number[id(x)]})" if id(x) in number
                                        else " (in no group)") for x in also]
            out.append("  Also like: " + (_some(where, 3) if names >= 0 else
                                          F._plural(len(also), "table") + " elsewhere on the map"))
        if not_kept := _not_kept(group, names):
            out.append(not_kept)
        if sum(len(line) + 1 for line in out) <= room:
            break
    return out


MAP_SAYS = ("Tables that the facts measure as near-copies, or as likely to hold the same "
            "thing, are grouped with what was measured; nobody has checked what they mean. "
            "`truequery facts table NAME` shows one in full.")


def _code() -> str:
    """What the map is worked out by: this TrueQuery's version and source."""
    # The version covers every release. In an editable install, a change to
    # a module the map uses other than these four keeps an older map.json
    # until the facts change: `facts forget`, or a new build, clears it.
    from truequery import __version__, measure, measurelinks
    out = hashlib.sha256(__version__.encode())
    for module in (sys.modules[__name__], F, measure, measurelinks):
        try:
            with open(module.__file__, "rb") as handle:
                out.update(handle.read())
        except (OSError, TypeError):
            return ""
    return out.hexdigest()


_CODE = None    # _code(), once: tests set another


def kept_map(root: str, name: str, connections: dict
             ) -> tuple[str, list[list[str]], Facts | None]:
    """`database_map` of the connection's facts, and the facts when they
    were read: worked out once for the same facts files and the same
    TrueQuery, and kept as map.json in the store's folder. Not for a build
    that isn't finished. Raises Unanswered."""
    global _CODE
    if _CODE is None:
        _CODE = _code()
    key = None
    try:
        target = F.resolve(root, name, connections, any_schema=True, must_exist=False)
        stores = F.stores_for(target)
        texts = [(os.path.basename(s.folder), s.facts_text(), s.map_text() if not n else "")
                 for n, s in enumerate(stores)] if stores and _CODE else []
        if texts and all(text for _, text, _ in texts) and not any(
                F.PROGRESS in s.files()[0] for s in stores):
            digest = hashlib.sha256(json.dumps(
                [_CODE, name, target.kind, target.id,
                 [(folder, s.meta(), text) for (folder, text, _), s in zip(texts, stores)]],
                sort_keys=True).encode("utf-8"))
            key = digest.hexdigest()
            # Never kept inside the project: what is there gets committed and
            # shared (a build refuses such a folder; this one was put there).
            F.require_outside(root)
    except (F.FactsError, ValueError, RecursionError):
        key = None
    if key is not None:
        try:       # a damaged file is worked out again and replaced
            kept = json.loads(texts[0][2] or "null")
        except (ValueError, RecursionError):
            kept = None
        if isinstance(kept, dict) and kept.get("key") == key and \
                isinstance(kept.get("head"), str) and isinstance(kept.get("blocks"), list) \
                and all(isinstance(b, list) and all(isinstance(x, str) for x in b)
                        for b in kept["blocks"]):
            return kept["head"], kept["blocks"], None
    facts = load(root, name, connections, values=False)
    head, blocks = database_map(facts)
    if key is not None and not any(db.unfinished for db in facts.databases):
        with contextlib.suppress(F.FactsError, OSError, ValueError):
            stores[0].write_map(json.dumps({"version": 1, "key": key, "head": head,
                                            "blocks": blocks}, ensure_ascii=True) + "\n")
    return head, blocks, facts


def database_map(facts: Facts) -> tuple[str, list[list[str]]]:
    """(the heading of every page, the blocks): what the map is, said on
    the first page only, then each table once, by name; a group stands where
    its first table would."""
    groups = _map_groups(facts)
    number = {id(t): n for n, (group, _, _) in enumerate(groups, 1) for t, _, _ in group}
    tables = facts.tables
    views = sum(t.entry["type"] == "view" for t in tables)
    cut = any(len(t.shown) > NAME_CHARS for t in tables)
    head = first_line(facts)
    room = PAGE_CHARS - len(head) - 80        # as `pages` counts
    firsts = {id(group[0][0]): (group, also, chain) for group, also, chain in groups}
    blocks = [[db.unfinished + "."] for db in facts.databases if db.unfinished]
    blocks.append([
        f"Map: {F._plural(len(tables), 'table')}"
        + (f" ({views} of them {'a view' if views == 1 else 'views'})" if views else "")
        + f", each once, by name. {MAP_SAYS}"
        + (f" The build keeps at most {COPIES_PER_TABLE} near-copies for each table and left out "
           f"{left:,} more near-copy pairs: a family of near-copies can be split over "
           "several groups." if (left := sum(_left_out(db) for db in facts.databases)) else "")
        + (f" A name with … in it is longer than {NAME_CHARS} characters: `truequery facts "
           "search` with a word of it gives it whole." if cut else "")])
    for t in sorted(tables, key=_by_name):
        if id(t) in firsts:
            group, also, chain = firsts[id(t)]
            blocks.append(_group_block(facts, number[id(t)], len(groups), group, also,
                                       number, room, chain))
        elif id(t) not in number:
            blocks.append(["- " + _map_line(t)])
    return head, blocks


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
    nothing, direct = [w for w in direct if w.nothing], [w for w in direct if not w.nothing]
    strong = [w for w in direct if w.rank != WEAK]
    weak = [w for w in direct if w.rank == WEAK]
    shared = [w for w in _shared(a, b, [*direct, *nothing]) if not w.nothing] \
        if a is not b else []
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
            paths, count = _paths(a, b, only=_counted if strong or shared else None)
            if not (strong or shared or paths or weak):
                paths, count = _paths(a, b, weak=True)
            if not (strong or shared or paths or weak or nothing):
                paths, count = _paths(a, b, empty=True)
    # Next to a join that repeats one side at most, those that repeat both
    # are a line, not a choice.
    worse = [w for w in shared if not _keeps([w])] if any(
        _keeps([w]) for w in [*strong, *shared]) else []
    shared = [w for w in shared if w not in worse]
    if strong or shared:
        blocks += _ways_blocks(a, b, [*strong, *shared], paths)
    elif nothing and (paths or weak):
        # Said first: what follows can fill a page.
        blocks.append([f"{a.shown} to {b.shown}: {_some([w.on() for w in nothing], BEST)} "
                       f"return{'s' if len(nothing) == 1 else ''} no rows (why: at the end)."])
    # Short, and before the paths: those can fill pages.
    short: list[list[str]] = []
    if a is not b:
        below = [w for w in _candidates(a) if w.b is b]
        if below:
            short.append([BELOW + ":", *(_below_line(w, True) for w in below[:BEST])])
        short += _same_name(a, b, [*strong, *shared][:BEST + 6] + worse[:BEST]
                            + weak[:BEST] + nothing[:BEST] + below[:BEST])
    if paths:
        more = _paths_blocks(a, b, paths, count, bool(strong or shared or nothing))
        first = 2 if count > 1 else 1       # what was found, and what tells them apart
        blocks += [*more[:first], *short, *more[first:]]
    elif strong or shared:
        blocks += short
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
            blocks += [_way_block(w, n) for n, w in enumerate(weak[:BEST], 1)] + short
    missing = list(dict.fromkeys(_missing_lines(a, True) + _missing_lines(b, True)))
    if not (strong or shared or paths or weak):
        [said] = _no_path(a, b, missing, nothing)
        blocks += [said[:1], *short, said[1:]]
    if (strong or shared or paths or weak) and missing:
        blocks.append(["There may be more than this:", *missing])
    if not strong and (shared or paths or weak) and (guesses := _guesses(a, b)):
        blocks.append([f"A guess, not a link: {_some(guesses, BEST)}. The names fit, but the "
                       "numbers on the right only count rows (like 1, 2, 3 or 10, 20, 30), "
                       "so any such values would fit. Check first that they mean the same."])
    if nothing:
        blocks.append(["No use as it is, because it returns no rows:" if len(nothing) == 1
                       else "No use as they are, because they return no rows:"])
        blocks += [_way_block(w, n) for n, w in enumerate(nothing[:BEST], 1)]
    if paths and not missing and (more := _more_text(a.db, (a, b))):
        blocks.append([more])
    return blocks


def _keeps(path: list[Way]) -> bool:
    """Whether the rows of one table at least come out once each."""
    return len(_repeated(path)) <= len(path) or any(
        not w.unique and not (w.a_rows and w.b_rows) for w in path)


def _counted(path: list[Way]) -> bool:
    """The same, and not only because nobody counted."""
    return _keeps(path) and all(w.a_rows and w.b_rows for w in path)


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
        f"One path of {steps} steps was found, through {middles[0]}." if count == 1 else
        f"{count:,} paths of {steps} steps, equally short, through "
        f"{_some(middles, 8)}. Those that repeat rows of the fewest tables come first; "
        "which one is right depends on what the tables in the middle mean."
    ) + ("" if not any(w.nothing for w in paths[0]) else " It returns no rows."
         if count == 1 else " None of them returns rows.") + " Longer paths aren't listed."
    blocks = [[head], *([_differ(paths)] if count > 1 else []),
              *(_path_block(p, n) for n, p in enumerate(paths, 1))]
    if count > len(paths):
        blocks.append([f"{count - len(paths):,} more aren't listed."])
    return blocks


def _differ(paths: list[list[Way]]) -> list[str]:
    """One line for each of the best equal paths: what tells them apart."""
    said = []
    for p in paths[:6]:
        fit = [_fit(w.a, w.a_cols[0], w.b, w.b_cols[0]) for w in p]
        names = "the column names fit" if min(fit) > 1 else \
            "the column names fit in part" if max(fit) else "on the values alone"
        shares = "" if p[0].share is None or p[-1].back is None else (
            f"; finds {_pct(p[0].share)} of {_said(p[0].a, p[0].a_cols)} and "
            f"{_pct(p[-1].back)} of {_said(p[-1].b, p[-1].b_cols)}")
        said.append((" -> ".join(w.b.shown for w in p[:-1]),
                     ", ".join(_size(w.b) for w in p[:-1]) + f"; {names}{shares}"))
    return ["What differs:" if len({what for _, what in said}) > 1 else
            "The facts don't tell them apart:",
            *(f"- through {middle}: {what}" for middle, what in said)]


def _no_path(a: Table, b: Table, missing: list[str], nothing: list[Way]) -> list[list[str]]:
    if a is b:
        out = [f"No column of {a.shown} was found to point at {a.shown} itself."]
    else:
        out = [f"No path from {a.shown} to {b.shown}"
               + (" that returns rows" if nothing else "")
               + f" was found in up to {MAX_STEPS} steps."]
    missing = missing + _gaps(a.db, (a, b)) + _never_compared(a.db, (a, b))
    if missing:
        out += ["There may be another, because not everything was compared:"
                if any(w.b is b for w in _candidates(a)) else
                "There may be one all the same, because not everything was compared:",
                *missing]
    else:
        out.append("Every table and column was measured, and the likeliest pairs "
                   "of columns compared.")
    out.append("A link the values and the names don't show is still possible, and so is "
               "one of two columns together that isn't declared.")
    unsure = [c for c in a.db.doc["cant_tell"] if c["table"] not in (a.name, b.name)]
    by_name = {t.name: t for t in a.db.tables}
    for why, said in ((F.VALUES_ONLY, "may point at a key, and nothing says which"),
                      (F.ROW_NUMBERS, "fit a key by name, but one that only counts rows, "
                                      "so a link is a guess")):
        some = [by_name[c["table"]].dot(c["column"]) for c in unsure if c["why"] == why]
        if some:
            out.append(f"In other tables, these numbers {said}: {_some(some, 6)}.")
    out += filter(None, [_uncounted(a.db), _unlooked(a.db)])
    out += [line for t in dict.fromkeys((a, b)) for line in _cant_tell(t)]
    return [out]


def _same_name(a: Table, b: Table, shown: list[Way]) -> list[list[str]]:
    """The columns of one name in both tables that the rest of the answer
    (the joins `shown`, what it says of near-copies, a guess) doesn't speak
    of: a reader would think of them first."""
    told = {pair for w in shown for pair in zip(w.a_cols, w.b_cols)}
    told |= {(a.column(k), b.column(k)) for c in a.db.copies.get(a.name, ())
             if b.name in c["tables"] and "key" in c
             and len(c["key"]["columns"]) == 1 for k in c["key"]["columns"]}
    told |= {(a.column(c["column"]), b.column(c["column"]))
             for t, other in ((a, b), (b, a)) for c in a.db.doc["cant_tell"]
             if c["table"] == t.name and c["why"] == F.ROW_NUMBERS
             and (not (fits := _row_numbers(t, c)) or other in [k for k, _ in fits])}
    named = {on for w in shown[:BEST] for on in w.others[:BEST]}    # "the same goes for"
    n, usual, found = len(a.db.tables), 0, []
    for c in a.columns:
        its = b.column(c)
        if its is None or (c, its) in told or {
                f"{a.dot(c)} = {b.dot(its)}", f"{b.dot(its)} = {a.dot(c)}"} & named:
            continue
        tables = sum(t.column(c) is not None for t in a.db.tables)
        # A load date is in both because it is everywhere; an id may be so too
        # and still be the join.
        if tables > max(n, SMALL_SCHEMA) * (IN_MOST_IDS if idish(c) else IN_MOST):
            usual += 1
            continue
        share, back = _in_common(a, c, b, its)
        said = a.col(c)
        if share is not None:
            said += f" {_pct(share)}"
            if back >= 2 * share and back - share >= 0.05:
                said += f" ({_pct(back)} the other way)"
        why = "" if share is not None else \
            "empty in one of them" if _empty(a, c) or _empty(b, its) else \
            "never compared" if _never(a, c) or _never(b, its) else "share not known"
        found.append((why, share is None, not idish(c), -max(share or 0, back or 0), tables,
                      len(found), said))
    if not found:
        return []
    found.sort(key=lambda f: f[1:])
    listed, left = found[:MAX_SAME], len(found) - MAX_SAME
    known = [f[-1] for f in listed if not f[0]]
    parts = [f"share of the values in {a.shown} that {b.shown} has: {', '.join(known)}"
             if known else "",
             *(f"{why}: {', '.join(some)}"
               for why in ("share not known", "never compared", "empty in one of them")
               if (some := [f[-1] for f in listed if f[0] == why])),
             f"{left:,} more" if left > 0 else "",
             f"left out: {F._plural(usual, 'name')} that most tables have" if usual else ""]
    return [["Same name in both, not listed above; " + "; ".join(filter(None, parts)) + "."]]


def _in_common(a: Table, c: str, b: Table, its: str
               ) -> tuple[float | None, float | None]:
    """(the share of a's values in b, the share of b's in a) where the
    database counted them, as a join compares them; else None twice. Neither
    lists of values nor ranges say it: what the database calls equal can be
    spelled in two ways."""
    on = {f"{a.dot(c)} = {b.dot(its)}", f"{b.dot(its)} = {a.dot(c)}"}
    for w in [*_ways(a).get(b.name, ()), *(w for w in _candidates(a) if w.b is b)]:
        if len(w.a_cols) == 1 and None not in (w.share, w.back) and (
                (w.a_cols[0], w.b_cols[0]) == (c, its) or on & set(w.others)):
            return w.share, w.back
    for s in a.db.doc["same_names"]:
        if s["column"].lower() == c.lower() and set(s["tables"]) == {a.name, b.name}:
            return tuple(s["share"] if s["tables"][0] == a.name else s["share"][::-1])
    return None, None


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
    the closest real names, or "" (also when there are no facts, or
    anything goes wrong here: the query's own error is the answer). Names
    only. `unknown`: ("table" or "column", the name)."""
    try:
        return _hint(load(root, connection, connections, values=False), unknown, sql)
    except Exception:  # noqa: BLE001
        return ""


def _hint(facts: Facts, unknown: tuple[str, str], sql: str) -> str:
    kind, wrong = unknown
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
            "later changes to the data aren't in them." + (
                f" Lines saying \"dbt test\" are what the tests in {facts.dbt} declare."
                if facts.dbt else ""))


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
        for part in _wrapped(line, width=room - 100):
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
        raise NoConnection("name a connection with --connection ("
                           + (", ".join(sorted(connections)) + " are declared"
                              if connections else "DATA.md declares none") + ")")
    return found


def answer(root: str, config: dict, question: str, args: list[str],
           connection: str | None = None, page: int = 1) -> tuple[int, str, str]:
    """(exit code, stdout, stderr). 0 answered, also when nothing matched;
    2 no facts, no such table, or no such page."""
    LAST.clear()
    if any(len(a) > MAX_QUESTION for a in args):
        return 2, "", f"truequery: that is over {MAX_QUESTION} characters"
    named = ""
    try:
        named = connection_name(connection, config)
        if question == "map":
            if args:
                raise Unanswered("facts map takes no words: it lists every table")
            head, blocks, facts = kept_map(root, named, config.get("connections") or {})
        else:
            facts = load(root, named, config.get("connections") or {},
                         values=question != "name")
            head = first_line(facts)
            blocks = {"search": search, "table": table, "path": path, "name": name
                      }[question](facts, *args)
    except Unanswered as exc:
        LAST.update(no_facts=isinstance(exc, NoFacts),
                    no_connection=isinstance(exc, NoConnection))
        return 2, "", f"truequery: {exc}"
    except Exception as exc:  # noqa: BLE001 - a facts file that contradicts itself
        LAST.update(no_facts=True)
        return 2, "", (f"truequery: connection {_escape(named)}: the facts can't be used "
                       f"({type(exc).__name__}). Measure again: {make(named)}")
    unfinished = [[db.unfinished + "."] for db in facts.databases if db.unfinished] \
        if facts else []
    if question in ("search", "name"):
        blocks = unfinished + blocks
    found = pages(head, blocks)
    if not 1 <= page <= len(found):
        return 2, "", (f"truequery: there is no page {page}: the answer has "
                       f"{F._plural(len(found), 'page')}")
    LAST.update(unfinished=bool(unfinished))
    return 0, found[page - 1], ""


def context_lines(root: str, config: dict) -> list[str]:
    """For `truequery context`: one line for each connection with facts.
    Nothing about one without: a build is the user's to start."""
    connections = config.get("connections") or {}
    chosen = config.get("default_connection") or (
        next(iter(connections)) if len(connections) == 1 else None)
    out = []
    for name in sorted(connections):
        try:
            target = F.resolve(root, name, connections, any_schema=True, must_exist=False)
            done, going, every = [], False, 0
            for store in F.stores_for(target):
                doc, known = store.facts(), store.meta().get("tables")
                going = going or not doc
                tables = (doc or _so_far(store))["tables"].values()
                done += [t["measured"]["at"] for t in tables if "measured" in t]
                every += max(sum(t["type"] != "view" for t in tables),
                             known if isinstance(known, int) else 0)
        except Exception:  # noqa: BLE001, S112 - context must never fail on this
            continue
        if not done:
            continue
        first, last = _day(min(done)), _day(max(done))
        when = f"on {first}" if first == last else f"{first} to {last}"
        option = "" if name == chosen else \
            f"--connection {SA.arg(name) or '<connection>'} "
        of = f"{len(done):,} of {F._plural(every, 'table')}" if every > len(done) else \
            F._plural(len(done), "table")
        out.append(f"FACTS: {SA.shown(name)}: {of} measured {when}"
                   + (" (the build isn't finished)" if going else "")
                   + f"; `{f'truequery facts map {option}'.rstrip()}` lists every "
                   + ("measured table, " if going else "table, ")
                   + f"`truequery facts search {option}<words>` finds some (or the MCP tool "
                     "truequery_facts)")
    return out
