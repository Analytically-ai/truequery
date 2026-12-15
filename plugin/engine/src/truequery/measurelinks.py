"""Links between tables, how many rows each side has per value, and tables
that are near-copies of each other, for `measure.py`.

A database of 800 columns has hundreds of thousands of pairs. Each step
drops pairs with facts already in hand, cheapest first: types, how many
values each side has, names, number ranges, then a sketch (the smallest
hashes of a column's values, in memory only, never written). What is left
is counted in the database, which compares values its own way.

Being contained isn't enough to be a link. Two columns numbered 1 to n
contain each other by accident, so a link needs a second reason, kept with
it as `why`:

- the names say so (`customer_id` and `customer_id`, or `customers.id`);
- or the values do: so many of them match, in a range so thinly filled,
  that accident is out. For numbers the same values are also looked up
  shifted by 1, 10 and 100; what is still found is the chance of a match;
- or the name shares a part with one key only (`vendjoin`, `vendor_trace`),
  and the values cover most of it.

Columns that hold the same values, unique in two tables or more, are
stored once as a group, not as a link for every two of them. A
number column that nothing but its values ties to a key counting 1, 2, 3
is listed as `cant_tell`.
"""

from __future__ import annotations

import math
from array import array
from bisect import bisect_right
from dataclasses import dataclass, field
from itertools import groupby

from truequery import facts as F
from truequery.measure import (
    ID_ENDS, ID_WORDS, MIN_KEY_ROWS, Reader, Table, _digest, _Failed, _now,
    _singular, idish, joinable, words)
from truequery.measuresql import DATE, NUMBER, TEXT

SKETCH = 5_000             # hashes kept per column
SKETCH_MARGIN = 0.1        # a sketch this far under the bar drops a pair
SKETCH_ENOUGH = 20         # fewer comparable hashes say nothing

NAMED_SHARE = 0.5          # of the values found, when the names fit too
VALUES_SHARE = 0.95        # when only the values say so
MIN_VALUES = 5             # distinct values, when only the values say so
MAX_CHANCE = 0.25          # ... and no more of them found after a shift
EVIDENCE = 7.0             # ... and one in 10^7 that they match by accident
SHIFTS = (1, 10, 100)
OVERLAP = 0.6              # of the smaller side, for a link with no key
PLAIN_VALUES = 20          # distinct values, for a no-key link on a plain name
MAX_TRIES = 8              # other columns tried in the database, per column
SHORT_WORD = 4             # letters that can stand for a longer word
PART = 3                   # letters a name shares with a key or its table
PART_COVERS = 0.5          # ... and the share of the key its values must cover
SMALL_VALUES = 3           # distinct texts, for a link to a small table
DENSE = 0.95               # a key this full of its range counts 1, 2, 3
CANT_TELL = 5              # columns listed per table

COPY_SCORE = 0.65          # columns in common / columns in either: one of
                           # five renamed still counts
COPY_COLUMNS = 3           # in common, at least
COPIES_PER_TABLE = 5

# A column that points at its own table's key rarely says the table's name.
SELF_WORDS = frozenset(map(_singular, (
    "parent", "manager", "supervisor", "boss", "superior", "ancestor", "root",
    "original", "previous", "prior", "next", "predecessor", "successor",
    "reply", "reports", "leader", "mentor", "referrer", "referred",
    "duplicate", "superseded", "replaced")))

# Names two tables share without being about the same thing.
WHEN_WORDS = frozenset({"date", "time", "day", "month", "year", "timestamp",
                        "datetime"})

PART_WHY = "part of the name"
FORMAT = 2                 # change it to work out the links again
LINK_WHATS = ("groups", "links", "link", "rows per value", "near-copies")


@dataclass(eq=False)
class Column:
    table: Table
    name: str
    family: str
    facts: dict
    is_key: bool
    core: list[str]                         # the name's words without `id`
    low: float | None = None                # numbers: range, in memory only
    high: float | None = None
    sketch: array | None = None
    cut: bool = False                       # the sketch isn't every value

    @property
    def distinct(self) -> int:
        return self.facts["distinct"]

    @property
    def numeric(self) -> bool:
        """Compares as a whole number: a number, or text that is all digits."""
        return self.family == NUMBER or bool(self.facts.get("digits"))


@dataclass
class Found:
    links: list[dict] = field(default_factory=list)
    near_copies: list[dict] = field(default_factory=list)
    missed: list[dict] = field(default_factory=list)
    groups: list[dict] = field(default_factory=list)
    cant_tell: list[dict] = field(default_factory=list)
    cant_tell_more: int = 0
    digest: str = ""
    reused: bool = False


# -- names ------------------------------------------------------------------------

def core(name: str) -> list[str]:
    """`customer_id`, `customerId` and `customerid` all give `customer`."""
    every = words(name)
    kept = [w for w in every if w not in ID_WORDS]
    if kept and kept == every and len(kept[-1]) >= 5:
        for end in ID_ENDS:
            if kept[-1].endswith(end):
                kept[-1] = kept[-1][:-len(end)]
                break
    return kept


def _same(a: str, b: str) -> bool:
    """One word, or a clear shortening of it (`cust`, `customer`)."""
    short, long = sorted((a, b), key=len)
    return a == b or (len(short) >= SHORT_WORD and long.startswith(short))


def names_fit(x: Column, k: Column) -> str | None:
    """Why the name of `x` says it points at `k`, or None."""
    if x.table is k.table:
        return "refers to its own table" if set(words(x.name)) & SELF_WORDS else None
    mine, table = x.core, _table_words(k.table)
    while len(mine) > 1 and mine[-1].isdigit():
        mine = mine[:-1]                # player_1, player_2
    if not mine or x.family == NUMBER and not idish(x.name) and _plural_name(x.name):
        return None                     # `votes` in a number column is a count
    if x.is_key and mine == _table_words(x.table) and mine not in (k.core, table):
        return None                     # its own table's id, not another's
    # The last word says what it is: `billing_customer_id` fits customers
    # and crm_customers; `customer_type_id` doesn't, nor does `order_id` fit
    # order_items. And the key must be that table's own id.
    if table and _same(mine[-1], table[-1]) and (
            all(any(_same(t, c) for c in mine) for t in table)
            or all(any(_same(t, c) for t in table) for c in mine)) and (
            not k.core or any(_same(t, c) for t in table for c in k.core)):
        return "named after the table"
    if k.core and mine[-len(k.core):] == k.core:
        return "same name"
    return None


def shared_part(x: Column, k: Column) -> int:
    """How many letters the last word of `x` shares with the start of the
    key's name or its table's, after what it shares with its own table:
    `vendjoin` and `vendor_trace`, `comm_locref` in `communication` and
    `location`. Or with their end, for a whole word: `hero`, `superhero`.
    0 when too few; below MIN_KEY_ROWS rows only a whole word counts."""
    if x.table is k.table or not x.core:
        return 0
    mine = x.core[-1].rstrip("0123456789")
    own = _common(mine, "".join(words(x.table.bare)))
    whole, mine = mine, mine[own if own >= PART and len(mine) - own >= PART else 0:]
    best = 0
    others = {*words(k.name), *words(k.table.bare), "".join(words(k.name)),
              "".join(words(k.table.bare))}
    for other in others:
        n = _common(mine, other)
        if len(mine) >= SHORT_WORD and other.endswith(mine):
            n = len(mine)
        if len(other) >= SHORT_WORD and whole.startswith(other):
            n = max(n, len(other))      # `sector_link` in sector_totals
        if n >= PART and other[:n] not in ID_WORDS and (
                k.is_key or n >= SHORT_WORD and n == len(other)):
            best = max(best, n)
    return best


def _common(a: str, b: str) -> int:
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return n


def _table_words(table: Table) -> list[str]:
    return [w for w in words(table.bare) if w not in ID_WORDS]


def _plural_name(name: str) -> bool:
    last = name.rstrip("_ ").lower()
    return last.endswith("s") and not last.endswith(("ss", "us", "is"))


# -- what can be said without asking the database ------------------------------------

def _comparable(a: Column, b: Column) -> bool:
    return (a.numeric and b.numeric) or (a.family == b.family != NUMBER)


def _room(k: Column) -> float:
    """How many different values could stand where the key's values are."""
    if k.numeric:
        return 1.0 if k.low is None else max(k.high - k.low + 1, 1.0)
    return 36.0 ** min(k.facts.get("max_length") or 1, 12)


def _evidence(values: int, share: float, chance: float) -> float:
    """About minus log10 of the odds that this share of `values` distinct
    values, or more, is found by accident, when each has `chance` to be."""
    chance = max(chance, 1e-12)
    if values < MIN_VALUES or share <= chance:
        return 0.0
    miss = 0.0 if share >= 1 else (1 - share) * math.log10((1 - share) / (1 - chance))
    return values * (share * math.log10(share / chance) + miss)


def _can_be(x: Column, k: Column, why: str | None, ranged: bool) -> bool:
    """Whether the pair could still be a link, on counts and, once they are
    read (`ranged`), number ranges."""
    if k.distinct < (NAMED_SHARE if why else VALUES_SHARE) * x.distinct:
        return False
    if x.low is not None and k.low is not None and (
            x.low > k.high or x.high < k.low):
        return False
    if why == PART_WHY:
        return k.distinct >= VALUES_SHARE * x.distinct and \
            x.distinct >= PART_COVERS * k.distinct
    if why:
        return True
    if not k.is_key:
        return _label_list(x, k)
    if x.family == DATE or x.distinct < MIN_VALUES:
        return False        # days are dense, and every table has them
    return (k.numeric and not ranged) or \
        _evidence(x.distinct, 1.0, k.distinct / _room(k)) >= EVIDENCE


def _label_list(x: Column, k: Column) -> bool:
    """Whether a text column could take its values from a small table's
    unique column: some distinct texts, not flags or single letters."""
    return (k.family == TEXT and not k.numeric and x.distinct >= SMALL_VALUES
            and x.facts["max_length"] > 1 and x.distinct < x.table.rows)


def _closeness(x: Column, k: Column) -> tuple:
    """Orders the columns of a group for a column pointing into it."""
    return (names_fit(x, k) is not None, k.is_key, shared_part(x, k),
            _common("".join(words(x.name)), "".join(words(k.name))),
            _first(k))


def _first(k: Column) -> bool:
    return k.table.meta.columns[0].name == k.name


def _one_part(x: Column, others: list[tuple]) -> list[tuple]:
    """A part of a name counts only when it points at one table: the
    longest part, among the keys the values leave, and when no full name
    fits. `others`: [(key, why, estimate)]."""
    parts = sorted(((shared_part(x, k), _first(k), n) for n, (k, why, _) in
                    enumerate(others) if why == PART_WHY), reverse=True)
    chosen = None
    if parts and not any(why and why != PART_WHY for _k, why, _g in others) and \
            len({id(others[n][0].table) for length, _f, n in parts
                 if length == parts[0][0]}) == 1:
        chosen = parts[0][2]
    out = []
    for n, (k, why, guess) in enumerate(others):
        if why == PART_WHY and n != chosen:
            why = None
            if not k.is_key or not _can_be(x, k, None, True):
                continue
        out.append((k, why, guess))
    return out


def _sift(pairs: list[tuple], bar) -> dict[str, dict]:
    """{table: {column: [(other, why, estimate)]}}: the pairs the sketches
    don't rule out, best first. `pairs` come grouped by their first column;
    `bar(why)` is the share a link needs."""
    out: dict[str, dict] = {}
    for _id, group in groupby(pairs, key=lambda p: id(p[0])):
        group = list(group)
        x = group[0][0]
        mine = set(x.sketch or ())
        keep = []
        for _x, k, why in group:
            guess = _estimate(x, mine, k)
            if guess is None or guess >= bar(why) - SKETCH_MARGIN:
                keep.append((k, why, guess))
        keep = _one_part(x, keep)
        keep.sort(key=lambda c: (c[1] is None, -(c[2] or 0), c[0].table.rows,
                                 c[0].table.name, c[0].name))
        if keep:
            out.setdefault(x.table.name, {})[x.name] = (x, keep)
    return out


def _estimate(x: Column, mine: set, k: Column) -> float | None:
    """The share of the smaller side's values in the other, from the
    sketches; None when they can't tell. Both sketches hold every hash up
    to the smaller of their ends, so up to there they compare exactly."""
    if not x.sketch or not k.sketch:
        return None
    end = min([c.sketch[-1] for c in (x, k) if c.cut], default=math.inf)
    size = min(bisect_right(x.sketch, end), bisect_right(k.sketch, end)) \
        if k.distinct < x.distinct else bisect_right(x.sketch, end)
    if size < (SKETCH_ENOUGH if end < math.inf else 1):
        return None
    return sum(1 for h in mine.intersection(k.sketch) if h <= end) / size


# -- asking the database --------------------------------------------------------------

class _Asker:
    def __init__(self, reader: Reader, sql, found: Found) -> None:
        self.reader, self.sql, self.found = reader, sql, found
        self.per_value: dict[tuple, dict | None] = {}

    def ranges(self, columns: list[Column]) -> None:
        """Smallest and largest of the number columns, one scan a table."""
        for table, group in groupby([c for c in columns if c.numeric],
                                    key=lambda c: c.table):
            cols = list(group)
            try:
                cells = self.reader.one(self.sql.ranges(table.sql_name, [
                    self.number(c) for c in cols]), table.rows)
            except _Failed:
                continue       # then no pair is dropped for its range
            for c, low, high in zip(cols, cells[::2], cells[1::2]):
                try:
                    c.low, c.high = float(low), float(high)
                except (TypeError, ValueError):
                    c.low = c.high = None

    def number(self, c: Column) -> str:
        return self.sql.numeric(c.name, c.family == TEXT)

    def sketch(self, c: Column) -> None:
        try:
            got = self.reader.rows(self.sql.sketch(
                c.table.sql_name, c.name, c.family, c.family == TEXT and c.numeric,
                SKETCH), c.table.rows, max_rows=SKETCH)
        except _Failed:
            return
        hashes = sorted({int(r[0]) for r in got if r[0] is not None})
        c.sketch, c.cut = array("q", hashes), len(got) == SKETCH

    def matched(self, a: Table, a_cols, b: Table, b_cols) -> int:
        return self.reader.one(self.sql.matched(
            a.sql_name, a_cols, b.sql_name, b_cols), a.rows + b.rows)[0]

    def chance(self, x: Column, k: Column) -> float:
        """The share of x's values still found after shifting them."""
        if not x.numeric:
            return min(k.distinct / _room(k), 1.0)
        found = max(self.reader.one(self.sql.matched_shifted(
            x.table.sql_name, self.number(x), k.table.sql_name, self.number(k), n),
            x.table.rows + k.table.rows)[0] for n in SHIFTS)
        return max(found, 1) / x.distinct

    def rows_per_value(self, table: Table, cols: list[str]) -> dict | None:
        """{mean, max, repeated}: rows per value, the most one value has,
        and the share of values with more than one row."""
        if [c.lower() for c in cols] in _unique(table):
            return {"mean": 1, "max": 1, "repeated": 0}
        at = (table.name, *cols)
        if at not in self.per_value:
            self.per_value[at] = None
            try:
                values, rows, most, repeated = self.reader.one(
                    self.sql.rows_per_value(table.sql_name, cols), table.rows)
            except _Failed as exc:
                self.found.missed.append({"what": "rows per value",
                                          "table": table.name,
                                          "columns": list(cols), **exc.why})
            else:
                if values:
                    self.per_value[at] = {
                        "mean": round(float(rows) / values, 3), "max": int(most),
                        "repeated": _share(int(repeated), values)}
        return self.per_value[at]

    def link(self, a: Table, a_cols, b: Table, b_cols, **more) -> dict:
        out = {"from": {"table": a.name, "columns": list(a_cols)},
               "to": {"table": b.name, "columns": list(b_cols)}, **more}
        if a.rows and b.rows and "not_measured" not in more:
            sides = {"from": self.rows_per_value(a, list(a_cols)),
                     "to": self.rows_per_value(b, list(b_cols))}
            out["rows_per_value"] = {k: v for k, v in sides.items() if v}
        return out

    def remember(self, links: list[dict]) -> None:
        """Rows per value that a stopped run already counted."""
        for link in links:
            for end, got in link.get("rows_per_value", {}).items():
                self.per_value[(link[end]["table"], *link[end]["columns"])] = got


def _unique(table: Table) -> list[list[str]]:
    measured = (table.entry.get("measured") or {}).get("keys") or []
    return [[c.lower() for c in k] for k in table.declared_keys + measured]


def _share(part: int, whole: int) -> float:
    """Rounded, but 1 only for all of them and 0 only for none."""
    if part >= whole:
        return 1
    return min(max(round(part / whole, 4), 0.0001), 0.9999) if part > 0 else 0


def _measured(share: float, back: float) -> dict:
    return {"at": _now(), "all_rows": True, "share": share, "share_back": back}


# -- near-copies ----------------------------------------------------------------------

def _near_copies(tables: list[Table], ask: _Asker, missed: list) -> list[dict]:
    """Pairs of tables with most of their columns in common, by name and
    type, empty tables too: an empty twin is the easiest to pick by
    mistake."""
    shapes = [(t, {n.lower(): c["type"] for n, c in
                   t.entry["declared"]["columns"].items()})
              for t in tables if t.rows is not None]
    pairs = []
    for i, (a, a_cols) in enumerate(shapes):
        for b, b_cols in shapes[i + 1:]:
            both = len(a_cols.items() & b_cols.items())
            score = both / (len(a_cols) + len(b_cols) - both)
            if both >= COPY_COLUMNS and score >= COPY_SCORE:
                pairs.append((-score, a.name, b.name, a, b, b_cols))
    pairs.sort(key=lambda p: p[:3])
    out, count, more = [], {}, 0
    for score, _a, _b, a, b, b_cols in pairs:
        if max(count.get(a.name, 0), count.get(b.name, 0)) >= COPIES_PER_TABLE:
            more += 1
            continue
        for t in (a, b):
            count[t.name] = count.get(t.name, 0) + 1
        out.append(_copy(a, b, -score, b_cols, ask))
    if more:
        missed.append({"what": "near-copies", "count": more, "reason": "too many"})
    return out


def _copy(a: Table, b: Table, score: float, b_cols: dict, ask: _Asker) -> dict:
    declared = a.entry["declared"]["columns"]
    common = [n for n, c in declared.items() if b_cols.get(n.lower()) == c["type"]]
    low = {n.lower() for n in common}
    out = {"tables": [a.name, b.name], "score": round(score, 3), "columns": common,
           "only_in": [[n for n in declared if n.lower() not in low],
                       [n for n in b.entry["declared"]["columns"]
                        if n.lower() not in low]],
           "rows": [a.rows, b.rows],
           "dates": [n for n in common if a.families[n] == DATE],
           "source": "measured", "at": _now()}
    if not (a.rows and b.rows):
        return out
    facts = [{n.lower(): c for n, c in t.entry["measured"]["columns"].items()}
             for t in (a, b)]
    for key in [k for k in _unique(a) + _unique(b) if set(k) <= low]:
        sizes = [f[key[0]].get("distinct") if len(key) == 1 else
                 t.rows if key in _unique(t) else None for t, f in zip((a, b), facts)]
        if not all(sizes):
            continue
        mine = [next(n for n in common if n.lower() == k) for k in key]
        try:
            n = ask.matched(a, mine, b, mine)   # names match in any case
        except _Failed as exc:
            out["not_measured"] = exc.why
        else:
            out["key"] = {"columns": mine, "share": [_share(n, s) for s in sizes]}
        break
    return out


# -- links ----------------------------------------------------------------------------

def _columns(tables: list[Table]) -> list[Column]:
    out = []
    for t in tables:
        if not t.rows:
            continue
        unique = _unique(t)
        for name, col in t.entry["measured"]["columns"].items():
            if t.entry["declared"]["columns"][name]["type"] not in (
                    "boolean", "timestamp") and joinable(t.families[name], col):
                out.append(Column(t, name, t.families[name], col,
                                  [name.lower()] in unique, core(name)))
    return out


def _is_target(k: Column) -> bool:
    """A key others can point at. A number that only happens to be unique
    (a rank, a year) isn't one unless it is declared, named as an id or the
    table's first column."""
    return k.is_key and (
        [k.name.lower()] in [[c.lower() for c in d] for d in k.table.declared_keys]
        or k.family == TEXT or _own_id(k) or _first(k))


def _own_id(k: Column) -> bool:
    return idish(k.name) or bool(k.core) and k.core == _table_words(k.table)


def _own_key(x: Column) -> bool:
    """A table's own id, rather than a column pointing at another's."""
    return x.is_key and (_first(x) or not x.core or x.core == _table_words(x.table))


def _small_targets(cols: list[Column]) -> list[Column]:
    """Columns of tables with too few rows to call anything a key, unique so
    far: ids, worth pointing at only by name, and texts (a list of
    statuses)."""
    return [c for c in cols if not c.is_key and c.table.rows < MIN_KEY_ROWS
            and c.distinct == c.table.rows
            and (_own_id(c) or _first(c) or c.family == TEXT)]


def _key_pairs(cols: list[Column]) -> list[tuple]:
    out = []
    targets = [c for c in cols if _is_target(c)] + _small_targets(cols)
    for x in cols:
        # A table's own id isn't a shortened name of another's.
        own = _own_key(x)
        for k in targets:
            if x is k or not _comparable(x, k):
                continue
            why = names_fit(x, k)
            if why is None and x.family != DATE and not own and (
                    _own_key(k) or not k.is_key) and shared_part(x, k) and \
                    _can_be(x, k, PART_WHY, False):
                why = PART_WHY
            if _can_be(x, k, why, False):
                out.append((x, k, why))
    return out


def _plain_pairs(cols: list[Column]) -> list[tuple]:
    """Columns of two tables with the same name, neither unique. A plain
    name (no id, no code) needs more: text with many values, so `status`
    and `type` don't count."""
    by_name: dict[tuple, list[Column]] = {}
    for c in cols:
        if not c.is_key and c.family != DATE and c.core and (
                idish(c.name) or c.family == TEXT and c.distinct >= PLAIN_VALUES
                and not c.facts.get("personal")
                and not WHEN_WORDS & set(words(c.name))):
            by_name.setdefault(tuple(c.core), []).append(c)
    return [(a, b, "same name") for a in cols
            for b in by_name.get(tuple(a.core), ()) if not a.is_key
            and a in by_name[tuple(a.core)] and a.table.name < b.table.name
            and _comparable(a, b)]


def _declared_links(tables: list[Table], foreign_keys, ask: _Asker) -> dict:
    """{table: [a function that measures one declared link]}."""
    by_name = {t.name.lower(): t for t in tables}
    by_name.update((t.name, t) for t in tables)    # `Orders` beside `orders`
    out: dict[str, list] = {}
    for fk in foreign_keys:
        a, b = (by_name.get(n) or by_name.get(n.lower())
                for n in (fk.relation, fk.to_relation))
        if a is None:
            continue
        to_cols = fk.to_columns or (b.meta.primary_key if b else ())
        if b is None or len(to_cols) != len(fk.columns):
            ask.found.missed.append({"what": "link", "table": a.name,
                                     "columns": _spelled(a, fk.columns),
                                     "reason": "other schema"})
            continue
        out.setdefault(a.name, []).append(
            (a, _spelled(a, fk.columns), b, _spelled(b, to_cols)))
    return out


def _spelled(t: Table, cols) -> list[str]:
    """The columns as the table spells them (SQLite's foreign keys can use
    another case)."""
    by_low = {c.name.lower(): c.name for c in t.meta.columns}
    return [by_low.get(c.lower(), c) for c in cols]


def _declared_link(a: Table, a_cols, b: Table, b_cols, ask: _Asker) -> dict:
    more: dict = {"source": "declared", "kind": "to a key"}
    if a.rows and b.rows:
        try:
            n = ask.matched(a, a_cols, b, b_cols)
            sizes = []
            for t, cols in ((a, a_cols), (b, b_cols)):
                col = t.entry["measured"]["columns"][cols[0]]
                sizes.append(col["distinct"] if len(cols) == 1 and "distinct" in col
                             else ask.reader.one(ask.sql.distinct_rows(
                                 t.sql_name, cols), t.rows)[0])
            if all(sizes):
                more["measured"] = _measured(*(_share(n, s) for s in sizes))
        except _Failed as exc:
            more["not_measured"] = exc.why
    elif a.rows is None or b.rows is None:
        more["not_measured"] = (a if a.rows is None else b).entry.get(
            "not_measured", {"reason": "not asked for"})
    return ask.link(a, a_cols, b, b_cols, **more)


def _key_link(x: Column, k: Column, why: str | None, ask: _Asker) -> dict | None:
    n = ask.matched(x.table, [x.name], k.table, [k.name])
    share, back = _share(n, x.distinct), _share(n, k.distinct)
    more: dict = {"source": "measured"}
    if why == PART_WHY and (share < VALUES_SHARE or back < PART_COVERS):
        return None
    if why is None:
        if share < (VALUES_SHARE if k.is_key else 1):
            return None
        chance = ask.chance(x, k)
        if k.is_key and (chance > MAX_CHANCE or
                         _evidence(x.distinct, share, chance) < EVIDENCE):
            return None
        why, more["chance"] = "values", round(chance, 4)
    if share < NAMED_SHARE:
        return None
    more["why"] = [why]
    # Both unique: one link, from the side that is contained in the other.
    if x.is_key and _is_target(x) and (back, names_fit(k, x) == "named after the table") \
            > (share, why == "named after the table"):
        more["why"] = [names_fit(k, x) or why]
        x, k, share, back = k, x, back, share
    more["kind"] = "to a key" if k.is_key else "no key"
    if k.table.rows < MIN_KEY_ROWS:
        more["small_table"] = True
    return ask.link(x.table, [x.name], k.table, [k.name],
                    measured=_measured(share, back), **more)


def _alike(cols: list[Column]) -> list[tuple[bool, list[Column]]]:
    """Columns that may hold the same values, with whether their names say
    so: as many different ones, and unique in two tables or more (with one
    key, a link to it says it all). Text and thinly spread numbers need no
    name; numbers that could match by accident need the same one, or a key
    whose name starts with it."""
    by: dict[tuple, list[Column]] = {}
    for c in cols:
        if c.family == DATE or c.distinct < MIN_VALUES:
            continue
        if _thin(c, c.distinct / _room(c)):
            by.setdefault((c.numeric, c.distinct), []).append(c)
        elif c.core and c.low is not None and (idish(c.name) or _is_target(c)):
            by.setdefault((True, c.distinct, *c.core), []).append(c)
    named = {at: g for at, g in by.items() if len(at) > 2}
    for (_n, distinct, *name), group in named.items():
        start = "".join(name)
        group += [k for (_m, d, *other), g in named.items()
                  if d == distinct and other != name and len(start) >= SHORT_WORD
                  for k in g if _first(k) and "".join(words(k.name)).startswith(start)]
    return [(len(at) > 2, g) for at, g in by.items() if _groupable(g)]


def _thin(c: Column, chance: float) -> bool:
    return chance <= MAX_CHANCE and _evidence(c.distinct, 1.0, chance) >= EVIDENCE


def _groupable(cols: list[Column]) -> bool:
    return len({id(c.table) for c in cols if c.is_key}) > 1


def _groups(cols: list[Column], twins: set, ask: _Asker) -> list[dict]:
    """Columns holding exactly the same values: same sketch, then each
    confirmed in the database against the first."""
    out, taken = [], set()
    for named, alike in _alike(cols):
        by: dict[bytes, list[Column]] = {}
        for c in alike:
            if c.sketch and id(c) not in taken:
                by.setdefault(c.sketch.tobytes(), []).append(c)
        for same in by.values():
            if not _groupable(same) or len({c.name.lower() for c in same}) == 1 \
                    and all(frozenset((a.table.name, b.table.name)) in twins
                            for a in same for b in same if a is not b):
                continue        # copies of one table say so already
            same.sort(key=lambda c: (not c.is_key, not _first(c), c.table.name, c.name))
            first, *rest = same
            try:
                if first.numeric and not named and not _thin(
                        first, ask.chance(first, first)):
                    continue
                held = [first] + [c for c in rest if ask.matched(
                    c.table, [c.name], first.table, [first.name]) >= first.distinct]
                if not _groupable(held):
                    continue
                members = [{"table": c.table.name, "column": c.name}
                           for c in held]
                for m, c in zip(members, held):
                    got = ask.rows_per_value(c.table, [c.name])
                    if got:
                        m["rows_per_value"] = got
                out.append({"columns": members, "distinct": first.distinct,
                            "source": "measured", "at": _now(), "all_rows": True})
                taken |= {id(c) for c in held}
            except _Failed as exc:
                ask.found.missed.append({"what": "groups", "table": first.table.name,
                                         "columns": [first.name], **exc.why})
    return out


def _one_per_group(pairs: list[tuple], group_of: dict[int, int]) -> list[tuple]:
    """No pair inside a group, one from a column to a group, and only the
    group's first column (or one whose name says so) pointing out of it."""
    out, best = [], {}
    firsts = {}
    for c, n in group_of.items():
        firsts.setdefault(n, c)
    for x, k, why in pairs:
        mine, theirs = group_of.get(id(x)), group_of.get(id(k))
        if mine is not None and (mine == theirs or why in (None, PART_WHY)
                                 and firsts[mine] != id(x)):
            continue
        if theirs is None:
            out.append((x, k, why))
            continue
        rank = _closeness(x, k)
        at = (id(x), theirs)
        if at not in best or rank > best[at][0]:
            best[at] = (rank, (x, k, why))
    out += [p for _rank, p in best.values()]
    order = {id(x): n for n, (x, _k, _w) in reversed(list(enumerate(pairs)))}
    return sorted(out, key=lambda p: order[id(p[0])])


def _cant_tell(cols: list[Column], linked: set[int], found: Found) -> None:
    """Number columns with no link whose values would fit keys that count
    1, 2, 3: named like an id, or covering much of such a key."""
    keys = [k for k in cols if k.numeric and k.is_key and _is_target(k)
            and k.distinct >= DENSE * _room(k)]
    by_table: dict[str, list] = {}
    for x in cols:
        if not x.numeric or x.low is None or x.distinct < MIN_VALUES or \
                id(x) in linked or _own_key(x):
            continue
        named = idish(x.name)
        if not named and _plural_name(x.name):
            continue
        fits = [k for k in keys if k.table is not x.table and k.low <= x.low
                and x.high <= k.high
                and (named or x.distinct >= PART_COVERS * k.distinct)]
        if fits:
            by_table.setdefault(x.table.name, []).append((not named, x, len(fits)))
    for rows in by_table.values():
        rows.sort(key=lambda r: r[0])
        found.cant_tell += [{"table": x.table.name, "column": x.name,
                             "keys_that_fit": n} for _, x, n in rows[:CANT_TELL]]
        found.cant_tell_more += max(0, len(rows) - CANT_TELL)


def _without_detours(links: list[dict], groups: list[dict]) -> list[dict]:
    """Without a link that only the values (or a part of a name) speak for,
    from a column that also points at the parent of that link's key: x to
    orders and orders to all_orders make x to all_orders enough."""
    group = {(m["table"], m["column"]): n for n, g in enumerate(groups)
             for m in g["columns"]}

    def end(link: dict, which: str):
        at = (link[which]["table"], *link[which]["columns"])
        return group.get(at, at)
    goes: dict = {}
    for link in links:
        goes.setdefault(end(link, "from"), {})[end(link, "to")] = link

    def detour(link: dict) -> bool:
        if link["source"] == "declared" or link["why"][0] not in (PART_WHY, "values"):
            return False
        x, k = end(link, "from"), end(link, "to")
        mine = link["measured"]
        # `up` is the larger: x covers less of it. So no two drop each other.
        return any(up in goes.get(k, ()) and "measured" in other
                   and other["measured"]["share"] >= mine["share"]
                   and other["measured"]["share_back"] < mine["share_back"]
                   for up, other in goes[x].items())
    return [link for link in links if not detour(link)]


def _plain_link(a: Column, b: Column, why: str, ask: _Asker) -> dict | None:
    n = ask.matched(a.table, [a.name], b.table, [b.name])
    if n < OVERLAP * min(a.distinct, b.distinct):
        return None
    return ask.link(a.table, [a.name], b.table, [b.name], source="measured",
                    kind="no key", why=[why], measured=_measured(
                        _share(n, a.distinct), _share(n, b.distinct)))


def _try(work: dict, make, linked: set, ask: _Asker) -> list[dict]:
    """The links of one table's columns, the likeliest others first."""
    out = []
    for _name, (x, others) in work.items():
        others = [o for o in others
                  if frozenset((id(x), id(o[0]))) not in linked]
        for n, (k, why, _guess) in enumerate(others):
            try:
                if n >= MAX_TRIES:
                    raise _Failed("too many")
                link = make(x, k, why, ask)
            except _Failed as exc:
                stop = exc.why["reason"] in ("too many", "budget")
                ask.found.missed.append(
                    {"what": "links", "table": x.table.name, "columns": [x.name],
                     "count": len(others) - n, **exc.why} if stop else
                    {"what": "link", "table": x.table.name, "columns": [x.name],
                     "to": k.table.name, "to_columns": [k.name], **exc.why})
                if stop:
                    break
                continue
            if link:
                out.append(link)
                linked.add(frozenset((id(x), id(k))))
    return out


def build(tables: list[Table], foreign_keys, reader: Reader, sql, store: F.Store,
          names: set[str], database: str, pieces: list[dict], old: dict,
          say) -> Found:
    found = Found(digest=_digest([FORMAT] + [
        [t.digest, t.rows, [[n, c.get("nulls"), c.get("distinct")] for n, c in
                            ((t.entry.get("measured") or {}).get("columns")
                             or {}).items()]] for t in tables]))
    if old.get("links_digest") == found.digest:
        for name in ("links", "groups", "near_copies", "cant_tell",
                     "cant_tell_more"):
            setattr(found, name, old[name])
        found.missed = [m for m in old["not_checked"] if m["what"] in LINK_WHATS]
        reader.spent, found.reused = dict(old["read"]), True
        return found
    ask = _Asker(reader, sql, found)
    done = {(p["kind"], p["name"]): p for p in pieces
            if p["piece"] == "links" and p["digest"] == found.digest}

    def piece(kind: str, name: str, work) -> dict:
        """One piece of work, or what a stopped run saved of it."""
        saved = done.get((kind, name))
        before, missed = dict(reader.spent), len(found.missed)
        if saved is None:
            saved = {"piece": "links", "kind": kind, "name": name,
                     "digest": found.digest, **work()}
            saved["not_checked"] = found.missed[missed:]
            saved["read"] = {k: reader.spent[k] - before[k] for k in before}
            store.add_piece(saved, names)
        else:
            found.missed += saved["not_checked"]
            reader.charge(saved["read"]["rows"], saved["read"]["queries"])
        ask.remember(saved.get("links", []))
        found.links += saved.get("links", [])
        return saved

    found.near_copies = piece("near-copies", database, lambda: {
        "near_copies": _near_copies(tables, ask, found.missed)})["near_copies"]
    twins = {frozenset(c["tables"]) for c in found.near_copies}

    cols = _columns(tables)
    at = {(c.table.name, c.name): c for c in cols}
    declared = _declared_links(tables, foreign_keys, ask)
    linked: set[frozenset] = set()     # ids of two columns
    points_at: dict[int, set] = {}

    def note(links: list[dict]) -> None:
        for link in links:
            ends = [at.get((link[e]["table"], link[e]["columns"][0]))
                    if len(link[e]["columns"]) == 1 else None for e in ("from", "to")]
            if all(ends):
                linked.add(frozenset(map(id, ends)))
                points_at.setdefault(id(ends[0]), set()).add(id(ends[1]))
    note([{"from": {"table": a.name, "columns": f}, "to": {"table": b.name, "columns": k}}
          for each in declared.values() for a, f, b, k in each])

    def open_pair(p) -> bool:
        """Not a declared link already, nor the same column of two twins."""
        return frozenset((id(p[0]), id(p[1]))) not in linked and not (
            p[0].name.lower() == p[1].name.lower()
            and frozenset((p[0].table.name, p[1].table.name)) in twins)

    sketched: set[int] = set()

    def sketch(some: list[Column]) -> None:
        for c in some:
            if id(c) in sketched:
                continue
            sketched.add(id(c))
            ask.sketch(c)
            if len(sketched) % 50 == 0:
                say(f"columns compared: {len(sketched):,}")
    key_pairs = [p for p in _key_pairs(cols) if open_pair(p)]
    ask.ranges(_used(cols, key_pairs))
    alike = {id(c) for _named, g in _alike(cols) for c in g}
    sketch([c for c in cols if id(c) in alike])
    found.groups = piece("groups", database, lambda: {
        "groups": _groups(cols, twins, ask)})["groups"]
    group_of = {id(at[(m["table"], m["column"])]): n
                for n, g in enumerate(found.groups) for m in g["columns"]}
    key_pairs = _one_per_group([p for p in key_pairs if _can_be(*p, True)], group_of)
    plain = _one_per_group([p for p in _plain_pairs(cols) if open_pair(p)], group_of)
    sketch(_used(cols, key_pairs + plain))
    work = _sift(key_pairs, lambda why: NAMED_SHARE if why else VALUES_SHARE)
    for t in tables:
        if t.name in declared or t.name in work:
            got = piece("to a key", t.name, lambda: {"links": [
                _declared_link(*d, ask) for d in declared.get(t.name, [])] + _try(
                work.get(t.name, {}), _key_link, linked, ask)})
            note(got["links"])
            say(f"links from {F.shown(t.name)}: {len(got['links']):,}")
    # Two columns that point at one key are joined through it; saying so
    # for every two of them would bury the rest.
    plain = [p for p in plain if not points_at.get(id(p[0]), set())
             & points_at.get(id(p[1]), set())]
    work = _sift(plain, lambda why: OVERLAP)
    for t in tables:
        if t.name in work:
            got = piece("no key", t.name, lambda: {
                "links": _try(work[t.name], _plain_link, linked, ask)})
            say(f"links without a key from {F.shown(t.name)}: {len(got['links']):,}")
    linked_before = found.links
    found.links = _without_detours(found.links, found.groups)
    _cant_tell(cols, {id(at[(link[e]["table"], c)]) for link in linked_before
                      for e in ("from", "to") for c in link[e]["columns"]
                      if (link[e]["table"], c) in at} | group_of.keys(), found)
    found.links.sort(key=lambda x: (x["from"]["table"], x["from"]["columns"],
                                    x["to"]["table"], x["to"]["columns"]))
    return found


def _used(cols: list[Column], pairs) -> list[Column]:
    ids = {id(c) for p in pairs for c in p[:2]}
    return [c for c in cols if id(c) in ids]
