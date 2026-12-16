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
number column that nothing but its values ties to a key counting 1, 2, 3,
or that only a name ties to one numbering its rows, is listed as `cant_tell`.

Pairs under those bars with something to them are `link_candidates`: for a
reader to judge, and nothing is worked out from them.
"""

from __future__ import annotations

import math
from array import array
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field, fields
from itertools import groupby

from truequery import facts as F
from truequery.measure import (
    COMPARE_SHARE, COUNT_WORDS, ID_ENDS, ID_WORDS, MIN_KEY_ROWS, Reader, Table,
    _digest, _Failed, _now, _singular, counts, idish, joinable, words)
from truequery.measuresql import DATE, NUMBER, TEXT

SKETCH = 5_000             # hashes kept per column
ALL_SKETCHES = 8_000_000   # ... and of all columns together: 64 MB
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
ON_STEP = 0.9              # of a counting column's numbers are on its step
STEPS = 1_000              # numbers read to see whether a column counts 10, 20, 30
CANT_TELL = 5              # columns listed per table, and per key name

# Pairs under the bars, for a reader to judge.
SOME_SHARE = 0.1           # of the values found, when the names fit
MOST_SHARE = 0.5           # ... when they don't
SOME_VALUES = 3            # found, at least
PER_COLUMN = 2             # candidates kept
PER_TABLE = 6
CANDIDATE_COST = 1         # extra queries for them, per table
CANDIDATE_QUERIES = 30     # ... and as many at least
SAME_NAMES = 10            # pairs of one name whose share is kept, per table
MAX_OWN_RULE = 1_000       # tables with a collation of their own that are read
SAME_TABLES = 12           # a name in more tables: only asked against a key

COPY_SCORE = 0.65          # columns in common / columns in either: one of
                           # five renamed still counts
COPY_COLUMNS = 3           # in common, at least
COPIES_PER_TABLE = 5
CONTAINED = 0.9            # of a smaller table's columns, in a larger one
CONTAINED_COLUMNS = 8      # ... and at least so many: every table has an
                           # id, a name and a date

# A column unique apart from its empty cells is pointed at like a key, with
# at most this share of them.
MAX_EMPTY = 0.1

KINDS = (F.NEAR_COPY, F.CUT_DOWN)

# A column that points at its own table's key rarely says the table's name.
SELF_WORDS = frozenset(map(_singular, (
    "parent", "manager", "supervisor", "boss", "superior", "ancestor", "root",
    "original", "previous", "prior", "next", "predecessor", "successor",
    "reply", "reports", "leader", "mentor", "referrer", "referred",
    "duplicate", "superseded", "replaced")))

# Names two tables share without being about the same thing.
WHEN_WORDS = frozenset({"date", "time", "day", "month", "year", "timestamp",
                        "datetime"})

PROBES = 8                 # hashes of a column looked up among the keys

PART_WHY = "part of the name"
FORMAT = 13                # change it to work out the links again
LINK_WHATS = ("groups", "links", "link", "rows per value", "near-copies")


@dataclass(eq=False)
class Column:
    table: Table
    name: str
    family: str
    facts: dict
    is_key: bool                            # or unique where filled
    core: list[str]                         # the name's words without `id`
    low: float | None = None                # numbers: range, in memory only
    high: float | None = None
    sketch: array | None = None
    cut: bool = False                       # the sketch isn't every value
    not_sketched: dict | None = None        # why
    counts_on: bool = False                 # numbers its own rows: 10, 20, 30

    @property
    def distinct(self) -> int:
        return self.facts["distinct"]

    @property
    def filled(self) -> int:
        """Rows with a value."""
        return self.table.rows - self.facts["nulls"]

    @property
    def alone(self) -> bool:
        """No value twice, so far: in a small table that is no key yet."""
        return self.is_key or self.distinct == self.filled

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
    link_candidates: list[dict] = field(default_factory=list)
    link_candidates_more: int = 0
    same_names: list[dict] = field(default_factory=list)
    digest: str = ""
    reused: bool = False
    # A limit was reached: the pieces the next run goes on from.
    to_go_on: list[dict] = field(default_factory=list)
    unsure: bool = False         # ... and which pairs to compare isn't settled
    # Tables whose rows aren't what their facts say: changed since.
    stale: list[Table] = field(default_factory=list)


@dataclass
class Side:
    """One side of a join: its distinct values and their rows, and how many
    of them the other side has (`met`) with how many rows."""
    distinct: int
    rows: int
    most: int
    repeated: int
    spellings: int
    met: int
    met_rows: int
    met_most: int
    met_repeated: int
    rule: str = ""             # which texts it calls equal; "" for other types

    @property
    def share(self) -> float:
        return _share(self.met, self.distinct)

    @property
    def rows_per_value(self) -> dict:
        """Over all its values."""
        return _per_value(self.distinct, self.rows, self.most, self.repeated)

    @property
    def rows_per_met(self) -> dict:
        """Over those in both: what a join repeats the other side's rows by.
        An order without a customer repeats no customer, however many such
        orders there are."""
        return _per_value(self.met, self.met_rows, self.met_most, self.met_repeated)


@dataclass
class Match:
    """What joining two columns gives, all counted in one statement."""
    a: Side
    b: Side
    pairs: int
    alike: int = 0             # the pairs that are one spelling

    @property
    def one_to_one(self) -> bool:
        """Each value meets at most one of the other side, in one spelling:
        then a side's own rows for it are what a join repeats."""
        return self.pairs == self.a.met == self.b.met and all(
            s.spellings == s.distinct for s in (self.a, self.b))

    @property
    def same_values(self) -> bool:
        return self.a.distinct == self.a.met == self.b.met == self.b.distinct

    @property
    def same_spellings(self) -> bool:
        """Every one of either side is in the other, byte for byte."""
        return self.alike == self.a.spellings == self.b.spellings


# -- names ------------------------------------------------------------------------

def core(name: str) -> list[str]:
    """`customer_id`, `customerId` and `customerid` all give `customer`."""
    every = words(name)
    kept = [w for w in every if w not in ID_WORDS]
    if kept and len(kept) == len(every) and len(kept[-1]) >= 5:
        for end in ID_ENDS:
            if kept[-1].endswith(end):
                kept[-1] = kept[-1][:-len(end)]
                break
    return kept


def _says(word: str, theirs: str) -> bool:
    """A column's word for a key's: the same, a clear shortening (`cust` for
    `customer`), or the same with an id word run on (`customercode`). Not
    `customercount`, `customerage`: more letters are another thing."""
    return word == theirs \
        or len(word) >= SHORT_WORD and theirs.startswith(word) \
        or len(theirs) >= SHORT_WORD and word.startswith(theirs) \
        and word[len(theirs):] in ID_WORDS


def names_fit(x: Column, k: Column) -> str | None:
    """Why the name of `x` says it points at `k`, or None."""
    if x.table is k.table:
        said = set(words(x.name))
        # `parent`, `reports_to`, `manager_id`; not `next_due_days`.
        return "refers to its own table" if said & SELF_WORDS and not counts(x.name) \
            and (idish(x.name) or not _plural_name(x.name) and said <= {
                *SELF_WORDS, *_table_words(x.table), "to", "by"}) else None
    if counts(x.name):
        return None
    mine, table = x.core, _table_words(k.table)
    while len(mine) > 1 and mine[-1].isdigit():
        mine = mine[:-1]                # player_1, player_2
    if not mine or _many(x):
        return None
    if x.is_key and mine == _table_words(x.table) and mine not in (k.core, table):
        return None                     # its own table's id, not another's
    # The last word says what it is: `billing_customer_id` fits customers
    # and crm_customers; `customer_type_id` doesn't, nor does `order_id` fit
    # order_items. And the key must be that table's own id.
    if table and _says(mine[-1], table[-1]) and (
            all(any(_says(c, t) for c in mine) for t in table)
            or all(any(_says(c, t) for t in table) for c in mine)) and (
            not k.core or any(_says(c, t) or _says(t, c)
                              for t in table for c in k.core)):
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
    if x.table is k.table or not x.core or counts(x.name) or _many(x):
        return 0
    whole, mine = _last_word(x)
    best = 0
    for other in _key_words(k):
        n = _common(mine, other)
        # What names the thing: `customer` in a key named `customerid` too.
        full = max((s for s in (len(other), *(len(other) - len(w) for w in ID_WORDS
                                              if other.endswith(w)))
                    if s <= n and (s >= SHORT_WORD or s == len(other))), default=0)
        if mine[n:] in COUNT_WORDS or full and mine[full:] not in ("", *ID_WORDS):
            continue                    # `custcount`; `customerage`
        if len(mine) >= SHORT_WORD and other.endswith(mine):
            n = len(mine)
        if len(other) >= SHORT_WORD and whole.startswith(other):
            n = max(n, len(other))      # `sector_link` in sector_totals
        if n >= PART and other[:n] not in ID_WORDS and (
                k.is_key or n >= SHORT_WORD and n == len(other)):
            best = max(best, n)
    return best


def _last_word(x: Column) -> tuple[str, str]:
    """The last word of a name, and what is left of it without the letters
    it shares with its own table."""
    whole = x.core[-1].rstrip("0123456789")
    own = _common(whole, "".join(words(x.table.bare)))
    return whole, whole[own if own >= PART and len(whole) - own >= PART else 0:]


def _key_words(k: Column) -> set[str]:
    return {*words(k.name), *words(k.table.bare), "".join(words(k.name)),
            "".join(words(k.table.bare))}


def _common(a: str, b: str) -> int:
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return n


def _table_words(table: Table) -> list[str]:
    return [w for w in words(table.bare) if w not in ID_WORDS]


def _many(x: Column) -> bool:
    """`votes` in a number column is how many."""
    return x.family == NUMBER and not idish(x.name) and _plural_name(x.name)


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


def _sift(x: Column, others: list[tuple], bar) -> list[tuple]:
    """[(other, why, estimate)]: those of `others` the sketches don't rule
    out, best first. `bar(why)` is the share a link needs."""
    mine, keep = set(x.sketch or ()), []
    for k, why in others:
        guess = _estimate(x, mine, k)
        if guess is None or guess >= bar(why) - SKETCH_MARGIN:
            keep.append((k, why, guess))
    keep = _one_part(x, keep)
    keep.sort(key=lambda c: (c[1] is None, -(c[2] or 0), c[0].table.rows,
                             c[0].table.name, c[0].name))
    return keep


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


def _meta(table: Table, name: str):
    return next(m for m in table.meta.columns if m.name.lower() == name.lower())


# -- asking the database --------------------------------------------------------------

class _Asker:
    def __init__(self, reader: Reader, sql, found: Found) -> None:
        self.reader, self.sql, self.found = reader, sql, found
        self.keep = SKETCH
        # (table, column, table, column) compared as `a = b`: how many
        # different values of each side the database found in the other. All
        # of them, and those of the piece being worked on.
        self.met: dict[tuple, list[int]] = {}
        self.fresh: dict[tuple, list[int]] = {}
        # Tables where `a = b` can find other texts than `b = a`.
        self.ordered: set[str] | None = None

    def worked(self) -> None:
        """One thing is finished: what doesn't fit now may the next run."""
        self.reader.busy = True

    def ranges(self, columns: list[Column]) -> None:
        """Smallest and largest of the number columns, one scan a table."""
        for table, group in groupby([c for c in columns if c.numeric],
                                    key=lambda c: c.table):
            cols = list(group)
            try:
                cells = self.reader.one(self.sql.ranges(table.sql_name, {
                    c.name: self.number(c) for c in cols}), table.rows)
            except _Failed as exc:
                self._unread(cols[0], exc)
                continue       # then no pair is dropped for its range
            for c in cols:
                try:
                    c.low, c.high = float(cells[c.name, "min"]), \
                        float(cells[c.name, "max"])
                except (TypeError, ValueError):
                    c.low = c.high = None

    def _unread(self, c: Column, exc: _Failed) -> None:
        """What says which columns could be links is missing."""
        self.found.missed.append({"what": "links", "table": c.table.name,
                                  "columns": [c.name], **exc.why})
        self.found.unsure = self.found.unsure or exc.why["reason"] in F.LIMITS

    def counting(self, columns: list[Column]) -> None:
        """Which unique columns of one name only number their rows: a
        `sort_order` in every lookup table fits all the others."""
        by: dict[str, list[Column]] = {}
        for c in columns:
            if c.is_key and c.numeric and c.core and c.low is not None and \
                    not (c.family == NUMBER and _is_target(c)) and not _named_key(c):
                by.setdefault(c.name.lower(), []).append(c)
        for c in (c for same in by.values() if len(same) > 1 for c in same):
            c.counts_on = not _thin(c, c.distinct / _room(c))
            if c.counts_on:
                continue
            try:
                got = self.reader.rows(self.sql.first_numbers(
                    c.table.sql_name, self.number(c), STEPS), c.table.rows,
                    max_rows=STEPS)
                c.counts_on = _counts_on(c, [int(v) for (v,) in got])
            except _Failed as exc:
                c.counts_on = True
                self._unread(c, exc)

    def number(self, c: Column) -> str:
        return self.sql.numeric(c.name, c.family == TEXT)

    def sketch(self, c: Column) -> None:
        try:
            got = self.reader.rows(self.sql.sketch(
                c.table.sql_name, c.name, c.family, c.family == TEXT and c.numeric,
                self.keep), c.table.rows, max_rows=self.keep)
        except _Failed as exc:
            c.not_sketched = exc.why
            return
        hashes = sorted({int(h) for (h,) in got if h is not None})
        c.sketch, c.cut = array("q", hashes), len(got) == self.keep

    @staticmethod
    def _ends(a: Table, a_cols, b: Table, b_cols) -> tuple:
        return (a.sql_name, [(c, a.families[c]) for c in a_cols],
                b.sql_name, [(c, b.families[c]) for c in b_cols])

    def match(self, a: Table, a_cols, b: Table, b_cols) -> Match:
        """`a` joined to `b`, in that order: SQLite takes the left side's
        collation."""
        cells = self.reader.one(self.sql.match(*self._ends(a, a_cols, b, b_cols)),
                                a.rows + b.rows)
        rules = {side: self.sql.rule_word(_meta(t, cols[0]), cells.pop((side, "rule")))
                 for side, t, cols in (("a", a, a_cols), ("b", b, b_cols))
                 if (side, "rule") in cells}
        cells = {n: int(c or 0) for n, c in cells.items()}
        got = Match(*(Side(**{f.name: cells[side, f.name] for f in fields(Side)
                              if f.name != "rule"}, rule=rules.get(side, ""))
                      for side in ("a", "b")), cells["pairs"], cells["alike"])
        for table, cols, side in ((a, a_cols, got.a), (b, b_cols, got.b)):
            facts = table.entry["measured"]["columns"].get(cols[0], {})
            if len(cols) == 1 and "distinct" in facts and (side.distinct, side.rows) \
                    != (facts["distinct"], table.rows - facts["nulls"]) \
                    and table not in self.found.stale:
                self.found.stale.append(table)
        if len(a_cols) == 1:
            pair = (a.name, a_cols[0], b.name, b_cols[0])
            self.met[pair] = self.fresh[pair] = [got.a.met, got.b.met]
        return got

    def counted(self, x: Column, k: Column) -> list[int] | None:
        """How many values of each side an earlier comparison of `x` to `k`
        found in the other."""
        return self.met.get((x.table.name, x.name, k.table.name, k.name))

    def one_order(self, a: Column, b: Column) -> bool:
        """Whether comparing the two once, in any order, is enough."""
        if a.family != TEXT or not self.sql.ordered:
            return True
        if self.ordered is None:
            try:
                self.ordered = {name for (name,) in self.reader.rows(
                    self.sql.ordered, 0, max_rows=MAX_OWN_RULE)}
            except _Failed:
                return False
        return len(self.ordered) < MAX_OWN_RULE and not \
            self.ordered & {a.table.bare, b.table.bare}

    def both_counted(self, a: Column, b: Column) -> list[int] | None:
        """The same, when it holds whichever column a join names first."""
        one, two = self.counted(a, b), self.counted(b, a)
        two = two and two[::-1]
        return (one or two) if one == two or self.one_order(a, b) else None

    def kinds(self, cols: list[Column]) -> list[list[Column]]:
        """Split into columns that compare in one way and spell their values
        alike, going by the first and the last (`same_spellings` goes by all).
        Two texts can each equal a third column's number (`01001`, `1001`), or
        its text under another rule, and not each other."""
        by: dict[tuple, list[Column]] = {}
        for c in cols:
            kind = (self.sql.compares_as(_meta(c.table, c.name)),)
            if c.family == TEXT:
                kind += tuple(self.reader.one(self.sql.text_rule(
                    c.table.sql_name, c.name), c.table.rows).values())
            by.setdefault(kind, []).append(c)
        return list(by.values())

    def chance(self, x: Column, k: Column, distinct: int) -> float:
        """The share of x's `distinct` values still found after shifting
        them."""
        if not x.numeric:
            return min(k.distinct / _room(k), 1.0)
        found = max(self.reader.one(self.sql.matched_shifted(
            x.table.sql_name, self.number(x), k.table.sql_name, self.number(k), n),
            x.table.rows + k.table.rows)["found"] for n in SHIFTS)
        return max(found, 1) / distinct

    def link(self, a: Table, a_cols, b: Table, b_cols, got: Match | None = None,
             **more) -> dict:
        """The link as stored; `got` is `a` matched to `b`. Rows per value
        are those of the values in both; without any, there are none."""
        out = {"from": {"table": a.name, "columns": list(a_cols)},
               "to": {"table": b.name, "columns": list(b_cols)}, **more}
        if got is None:
            return out
        out["measured"] = {"at": _now(), "all_rows": True, "share": got.a.share,
                           "share_back": got.b.share}
        if got.a.rule and got.b.rule:
            out["text_rules"] = {"from": got.a.rule, "to": got.b.rule}
        if got.one_to_one and got.pairs:
            out["rows_per_value"] = {"from": got.a.rows_per_met,
                                     "to": got.b.rows_per_met}
        elif got.pairs:
            try:
                out["rows_per_value"] = {
                    side: _per_value(**{n: int(c) for n, c in self.reader.one(
                        self.sql.joined_rows(*self._ends(a, a_cols, b, b_cols),
                                             of_a=side == "from"),
                        a.rows + b.rows).items()}) for side in ("from", "to")}
                out["counted_on_join"] = True
            except _Failed as exc:
                self.found.missed.append({
                    "what": "rows per value", "table": a.name, "columns": list(a_cols),
                    "to": b.name, "to_columns": list(b_cols), **exc.why})
        return out


def _unique(table: Table) -> list[list[str]]:
    measured = (table.entry.get("measured") or {}).get("keys") or []
    return [[c.lower() for c in k] for k in table.declared_keys + measured]


def _share(part: int, whole: int) -> float:
    """Rounded, but 1 only for all of them and 0 only for none."""
    if not 0 <= part <= whole or not whole:
        raise _Failed("counts don't add up")
    if part == whole:
        return 1
    return min(max(round(part / whole, 4), 0.0001), 0.9999) if part else 0


def _per_value(values: int, rows: int, most: int, repeated: int) -> dict:
    """Rows per value, the most one value has, and the share of values with
    more than one."""
    return {"mean": round(rows / values, 3) if rows != values else 1, "max": most,
            "repeated": _share(repeated, values)}


# -- near-copies ----------------------------------------------------------------------

def _near_copies(tables: list[Table], ask: _Asker, missed: list, was: dict
                 ) -> list[dict]:
    """Pairs of tables with most of their columns in common, or most of the
    smaller one's in the larger (a cut-down copy), by name and type, empty
    tables too: an empty twin is the easiest to pick by mistake. `was`:
    {the two tables: one an earlier build finished}."""
    shapes = [(t, {n.lower(): c["type"] for n, c in
                   t.entry["declared"]["columns"].items()})
              for t in tables if t.rows is not None]
    pairs = []
    for i, (a, a_cols) in enumerate(shapes):
        for b, b_cols in shapes[i + 1:]:
            both = len(a_cols.items() & b_cols.items())
            score = both / (len(a_cols) + len(b_cols) - both)
            part = both / max(1, min(len(a_cols), len(b_cols)))
            if both >= COPY_COLUMNS and score >= COPY_SCORE:
                pairs.append((0, -score, a.name, b.name, a, b, b_cols, part))
            elif both >= CONTAINED_COLUMNS and part >= CONTAINED:
                small, large, its = (a, b, b_cols) if len(a_cols) <= len(b_cols) \
                    else (b, a, a_cols)
                pairs.append((1, -score, small.name, large.name, small, large,
                              its, part))
    pairs.sort(key=lambda p: p[:4])
    out, count, more = [], {}, 0
    for contained, score, _a, _b, a, b, b_cols, part in pairs:
        if max(count.get(a.name, 0), count.get(b.name, 0)) >= COPIES_PER_TABLE:
            more += 1
            continue
        for t in (a, b):
            count[t.name] = count.get(t.name, 0) + 1
        out.append(was.get((a.name, b.name)) or {
            "kind": KINDS[contained], "contained": round(part, 3),
            **_copy(a, b, -score, b_cols, ask)})
        ask.worked()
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
        if not all(f[c].get("distinct") for f in facts for c in key):
            continue
        mine = _spelled(a, key)
        try:
            got = ask.match(a, mine, b, _spelled(b, key))
            out["key"] = {"columns": mine, "share": [got.a.share, got.b.share]}
        except _Failed as exc:
            out["not_measured"] = exc.why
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
                                  [name.lower()] in unique or "unique_where_filled"
                                  in col and col["nulls"] <= MAX_EMPTY * t.rows,
                                  core(name)))
    return out


def _is_target(k: Column) -> bool:
    """A key others can point at. A number that only happens to be unique
    (a rank, a year) isn't one unless it is declared, named as an id or the
    table's first column."""
    return k.is_key and (k.family == TEXT or _named_key(k))


def _named_key(k: Column) -> bool:
    """Declared, named as an id, or first in its table."""
    return [k.name.lower()] in [[c.lower() for c in d] for d in
                                k.table.declared_keys] or _own_id(k) or _first(k)


def _counts_on(c: Column, values: list[int]) -> bool:
    """Whether a column's numbers fill their range once it is divided by
    their step: 10, 20, 30, with a gap or an odd one too. `values` are the
    smallest, sorted; what they say must hold for all of them."""
    gaps = Counter(b - a for a, b in zip(values, values[1:]))
    if not gaps:
        return False
    usual = min(gaps, key=lambda g: (-gaps[g], g))
    for step in {usual, math.gcd(*gaps)}:
        rest = Counter(v % step for v in values).most_common(1)[0][0]
        on = [v for v in values if v % step == rest]
        chance = len(on) / ((on[-1] - on[0]) / step + 1)
        if len(on) >= ON_STEP * len(values) and (
                chance > MAX_CHANCE or _evidence(len(on), 1.0, chance) < EVIDENCE) \
                and (len(values) == c.distinct or not _thin(
                    c, min(c.distinct / ((c.high - c.low) / step + 1), 1.0))):
            return True
    return False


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


def _lists_of_one_thing(cols: list[Column], known: set[int]) -> list[Column]:
    """Number columns unique in two tables under one name: a short and a
    full list. Not when they only count: ranks, years, a sort order."""
    by: dict[str, list[Column]] = {}
    for c in cols:
        if c.is_key and c.core and c.family == NUMBER:
            by.setdefault(c.name.lower(), []).append(c)
    return [c for same in by.values() if len(same) > 1 for c in same
            if id(c) not in known and c.low is not None and not c.counts_on]


def _peers(groups: list[list[Column]]) -> dict[int, set]:
    """{a column's id: the ids of its group}. One set for all of a group: it
    can have thousands of columns."""
    out: dict[int, set] = {}
    for g in groups:
        out.update(dict.fromkeys(map(id, g), set(map(id, g))))
    return out


class _Others:
    """What each column could point at, worked out one column at a time. A
    schema of hundreds of tables has tens of millions of pairs: they are
    never in memory together, and most are never looked at, because the keys
    are looked up by the parts of a name that could fit, by how many values
    they have, and by a few hashes."""

    def __init__(self, cols: list[Column], is_open) -> None:
        self.cols, self.is_open = cols, is_open
        self.targets = [c for c in cols if _is_target(c)] + _small_targets(cols)
        self.targets += _lists_of_one_thing(cols, {id(k) for k in self.targets})
        self.by_name: dict[tuple, list[int]] = {}
        self.pools: dict[object, list[int]] = {True: [], TEXT: []}
        self.enough: list[float] = []      # fewest values that are evidence
        for n, k in enumerate(self.targets):
            for at in self._places(k):
                self.by_name.setdefault(at, []).append(n)
            if k.numeric:
                self.pools[True].append(n)
            if k.family == TEXT:
                self.pools[TEXT].append(n)
            chance = k.distinct / _room(k)
            self.enough.append(0 if not k.is_key else math.inf if chance >= 1
                               else max(MIN_VALUES, EVIDENCE / -math.log10(chance) - 1))
        self.group_of: dict[int, int] = {}
        self.first: dict[int, int] = {}    # group: the id of its first column
        self.holding: dict[int, array] | None = None
        self.blind: list[int] = []

    @staticmethod
    def _places(k: Column) -> set[tuple]:
        """Where `named` looks for a key, by the parts of its names."""
        out = {("own", k.table.name), ("core", *k.core)}
        table = _table_words(k.table)
        if table:
            out |= {("table", table[-1]), ("table", table[-1][:SHORT_WORD], "")}
        for word in _key_words(k):
            out |= {("start", word[:PART]), ("end", word[-SHORT_WORD:])}
        return out

    def named(self, x: Column) -> dict[int, str]:
        """{key: why} for the keys the name of `x` fits, in order."""
        # A table's own id isn't a shortened name of another's.
        part = x.family != DATE and not _own_key(x) and bool(x.core) and \
            not counts(x.name)
        at = {("own", x.table.name)}
        mine = x.core
        while len(mine) > 1 and mine[-1].isdigit():
            mine = mine[:-1]
        if mine:
            at |= {("table", mine[-1]), ("table", mine[-1][:SHORT_WORD], "")}
            at |= {("core", *mine[i:]) for i in range(len(mine))}
        if part:
            whole, left = _last_word(x)
            at |= {("start", whole[:PART]), ("start", left[:PART]),
                   ("end", left[-SHORT_WORD:])}
        out = {}
        for n in sorted({n for place in at for n in self.by_name.get(place, ())}):
            k = self.targets[n]
            if x is k or not _comparable(x, k):
                continue
            why = names_fit(x, k)
            if why is None and part and (_own_key(k) or not k.is_key) and \
                    shared_part(x, k) and _can_be(x, k, PART_WHY, True):
                why = PART_WHY
            if why:
                out[n] = why
        return out

    def _by_values(self, x: Column, among) -> list[int]:
        """Which of `among` only the values could tie `x` to."""
        if x.family == DATE or x.distinct < SMALL_VALUES:
            return []
        least = VALUES_SHARE * x.distinct
        return [n for n in among if self.enough[n] <= x.distinct
                and self.targets[n].distinct >= least and self.targets[n] is not x
                and _can_be(x, self.targets[n], None, True)]

    def _pool(self, x: Column) -> list[int]:
        return (self.pools[True] if x.numeric else []) + (
            self.pools[TEXT] if x.family == TEXT else [])

    def used(self) -> set[int]:
        """The ids of the columns in at least one pair: those to sketch."""
        out: set[int] = set()
        for x in self.cols:
            named = self.named(x)
            found = [n for n, why in named.items()
                     if _can_be(x, self.targets[n], why, True)]
            # Columns already in a pair need no second one.
            found += self._by_values(x, [
                n for n in self._pool(x) if n not in named
                and (id(x) not in out or id(self.targets[n]) not in out)])
            for n in found:
                if self.is_open(x, self.targets[n]):
                    out |= {id(x), id(self.targets[n])}
        return out

    def note_hashes(self) -> None:
        """Which keys hold a column's few smallest hashes. One that holds
        none of them can't hold nearly all its values."""
        wanted = {h for x in self.cols for h in (x.sketch or ())[:PROBES]}
        self.holding = {}
        for n, k in enumerate(self.targets):
            for h in k.sketch or ():
                if h in wanted:
                    self.holding.setdefault(h, array("I")).append(n)
            if not k.sketch or k.cut:
                self.blind.append(n)       # can't be ruled out that way

    def of(self, x: Column) -> list[tuple]:
        """[(key, why)] for one column, best of each group only."""
        named = self.named(x)
        probes = (x.sketch or ())[:PROBES]
        among = self._pool(x)
        if probes:
            held = {n for h in probes for n in self.holding.get(h, ())}
            held |= {n for n in self.blind if not self.targets[n].sketch
                     or self.targets[n].sketch[-1] < probes[-1]}
            among = sorted(held.intersection(among))
        found = [(n, why) for n, why in named.items()
                 if _can_be(x, self.targets[n], why, True)]
        found += [(n, None) for n in self._by_values(
            x, [n for n in among if n not in named])]
        return self.best([(self.targets[n], why) for n, why in sorted(
            found, key=lambda f: f[0]) if self.is_open(x, self.targets[n])], x)

    def best_named(self, x: Column) -> list[tuple]:
        """[(key, why, estimate)]: the one key the full name of `x` fits
        best, as `of` would put it first."""
        found = [(self.targets[n], why) for n, why in self.named(x).items()
                 if why != PART_WHY and _can_be(x, self.targets[n], why, True)]
        return _sift(x, self.best([(k, why) for k, why in found
                                   if self.is_open(x, k)], x),
                     lambda why: NAMED_SHARE)[:1]

    def set_groups(self, groups: list[list[Column]]) -> None:
        for n, columns in enumerate(groups):
            self.first[n] = id(columns[0])
            self.group_of.update((id(c), n) for c in columns)

    def best(self, others: list[tuple], x: Column) -> list[tuple]:
        """No pair inside a group, one from a column to a group, and only
        the group's first column (or one whose name says so) pointing out
        of it."""
        mine = self.group_of.get(id(x))
        out, best = [], {}
        for k, why in others:
            theirs = self.group_of.get(id(k))
            if mine is not None and (mine == theirs or why in (None, PART_WHY)
                                     and self.first[mine] != id(x)):
                continue
            if theirs is None:
                out.append((k, why))
                continue
            rank = _closeness(x, k)
            if theirs not in best or rank > best[theirs][0]:
                best[theirs] = (rank, (k, why))
        return out + [p for _rank, p in best.values()]


def _plain_names(cols: list[Column]) -> dict[int, list[Column]]:
    """{a column's id: the columns with its name}, for names neither side
    has unique. A plain name (no id, no code) needs more: text with many
    values, so `status` and `type` don't count."""
    by_name: dict[tuple, list[Column]] = {}
    for c in cols:
        if not c.is_key and c.family != DATE and c.core and (
                idish(c.name) or c.family == TEXT and c.distinct >= PLAIN_VALUES
                and not c.facts.get("personal")
                and not WHEN_WORDS & set(words(c.name))):
            by_name.setdefault(tuple(c.core), []).append(c)
    return {id(c): same for same in by_name.values() for c in same}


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
        mine, theirs = _spelled(a, fk.columns), b and _spelled(b, to_cols)
        if not mine or not theirs or len(mine) != len(theirs):
            # SQLite takes a key to a table or a column that isn't there.
            ask.found.missed.append({
                "what": "link", "table": a.name,
                **({"columns": mine} if mine else {}),
                **({"to": b.name} if b else {}),
                "reason": "no such key" if b else
                "no such table" if ask.sql.name == "sqlite" else "other schema"})
            continue
        out.setdefault(a.name, []).append((a, mine, b, theirs))
    return out


def _spelled(t: Table, cols) -> list[str] | None:
    """The columns as the table spells them (SQLite's foreign keys can use
    another case); None when one isn't in the catalog."""
    by_low = {c.name.lower(): c.name for c in t.meta.columns}
    found = [by_low.get(c.lower()) for c in cols]
    return found if all(found) else None


def _declared_link(a: Table, a_cols, b: Table, b_cols, ask: _Asker) -> dict:
    more: dict = {"source": "declared", "kind": "to a key"}
    if a.rows and b.rows:
        try:
            got = ask.match(a, a_cols, b, b_cols)
            if got.a.distinct and got.b.distinct:
                link = ask.link(a, a_cols, b, b_cols, got, **more)
                ask.worked()
                return link
        except _Failed as exc:
            more["not_measured"] = exc.why
    elif a.rows is None or b.rows is None:
        more["not_measured"] = (a if a.rows is None else b).entry.get(
            "not_measured", {"reason": "not asked for"})
    return ask.link(a, a_cols, b, b_cols, **more)


def _key_link(x: Column, k: Column, why: str | None, ask: _Asker) -> dict | None:
    got = ask.match(x.table, [x.name], k.table, [k.name])
    share, back = got.a.share, got.b.share
    more: dict = {"source": "measured"}
    if why == PART_WHY and (share < VALUES_SHARE or back < PART_COVERS):
        return None
    if why is None:
        if share < (VALUES_SHARE if k.is_key else 1):
            return None
        chance = ask.chance(x, k, got.a.distinct)
        if k.is_key and (chance > MAX_CHANCE or
                         _evidence(got.a.distinct, share, chance) < EVIDENCE):
            return None
        why, more["chance"] = "values", round(chance, 4)
    if share < NAMED_SHARE:
        return None
    more["why"] = [why]
    # Both unique: one link, from the side that is contained in the other.
    if x.is_key and (_is_target(x) or x.name.lower() == k.name.lower()) and \
            (back, names_fit(k, x) == "named after the table") \
            > (share, why == "named after the table"):
        more["why"] = [names_fit(k, x) or why]
        x, k = k, x
        got = ask.match(x.table, [x.name], k.table, [k.name]) if TEXT in (
            x.family, k.family) else Match(got.b, got.a, got.pairs)
    more["kind"] = "no key" if not k.is_key else \
        "to a key" if k.filled == k.table.rows else "unique where filled"
    if k.table.rows < MIN_KEY_ROWS:
        more["small_table"] = True
    return ask.link(x.table, [x.name], k.table, [k.name], got, **more)


def _alike(cols: list[Column]) -> list[tuple[bool, list[Column]]]:
    """Columns that may hold the same values, with whether their names say
    so: as many different ones, and unique in two tables or more (with one
    key, a link to it says it all). Text and thinly spread numbers need no
    name; numbers that could match by accident need the same one, or a key
    whose name starts with it."""
    by: dict[tuple, list[Column]] = {}
    for c in cols:
        if c.family == DATE or c.distinct < MIN_VALUES or c.counts_on:
            continue
        if _thin(c, c.distinct / _room(c)):
            by.setdefault((c.numeric, c.distinct), []).append(c)
        elif c.core and c.low is not None and (idish(c.name) or _is_target(c)):
            by.setdefault((True, c.distinct, *c.core), []).append(c)
    firsts: dict[int, list] = {}           # distinct: [(name, its columns)]
    for (_n, distinct, *name), group in by.items():
        if name:
            firsts.setdefault(distinct, []).append(
                (name, [k for k in group if _first(k)]))
    for (_n, distinct, *name), group in by.items():
        start = "".join(name)
        if len(start) >= SHORT_WORD:
            group += [k for other, keys in firsts[distinct] if other != name
                      for k in keys if "".join(words(k.name)).startswith(start)]
    return [(len(at) > 2, g) for at, g in by.items() if _groupable(g)]


def _thin(c: Column, chance: float) -> bool:
    return chance <= MAX_CHANCE and _evidence(c.distinct, 1.0, chance) >= EVIDENCE


def _groupable(cols: list[Column]) -> bool:
    return len({id(c.table) for c in cols if c.is_key}) > 1


def _of_one_kind(found, ask: _Asker):
    """Each of `found` in parts of one kind."""
    for same in found:
        if _groupable(same):
            try:
                yield from ask.kinds(same)
            except _Failed as exc:
                ask.found.missed.append({"what": "groups", "table": same[0].table.name,
                                         "columns": [same[0].name], **exc.why})


def _groups(cols: list[Column], twins: set, ask: _Asker, was: list[dict]
            ) -> list[dict]:
    """Columns holding exactly the same values: same sketch, then each
    confirmed in the database against the first. `was`: found before."""
    for why in (*F.LIMITS, F.TOO_LARGE):
        # Without its sketch a column is in no group.
        n = sum((c.not_sketched or {}).get("reason") == why for c in cols)
        if n:
            ask.found.missed.append({"what": "groups", "count": n, "reason": why})
    names = {(m["table"], m["column"]) for g in was for m in g["columns"]}
    out = list(was)
    taken = {id(c) for c in cols if (c.table.name, c.name) in names}
    for named, alike in _alike(cols):
        by: dict[bytes, list[Column]] = {}
        for c in alike:
            if c.sketch and id(c) not in taken:
                by.setdefault(c.sketch.tobytes(), []).append(c)
        for same in _of_one_kind(by.values(), ask):
            if not _groupable(same) or len({c.name.lower() for c in same}) == 1 \
                    and all(frozenset((a.table.name, b.table.name)) in twins
                            for a in same for b in same if a is not b):
                continue        # copies of one table say so already
            same.sort(key=lambda c: (not c.is_key, not _first(c), c.table.name, c.name))
            first, *rest = same
            try:
                if first.numeric and not named and not _thin(
                        first, ask.chance(first, first, first.distinct)):
                    continue
                held, sides, spelled = [first], [], True
                for c in rest:
                    got = ask.match(c.table, [c.name], first.table, [first.name])
                    if got.same_values:
                        held.append(c)
                        sides = (sides or [got.b]) + [got.a]
                        # Both like the first: then like each other.
                        spelled = spelled and got.same_spellings
                if not _groupable(held):
                    continue
                members = [{"table": c.table.name, "column": c.name,
                            "rows_per_value": side.rows_per_value}
                           for c, side in zip(held, sides)]
                out.append({"columns": members, "distinct": sides[0].distinct,
                            "source": "measured", "at": _now(), "all_rows": True,
                            "same_spelling": spelled})
                taken |= {id(c) for c in held}
                ask.worked()
            except _Failed as exc:
                ask.found.missed.append({"what": "groups", "table": first.table.name,
                                         "columns": [first.name], **exc.why})
    return out


def _cant_tell(cols: list[Column], linked: set[int], unread: set[int],
               found: Found) -> None:
    """Number columns with no link whose values would fit keys that count
    1, 2, 3: named like an id, or covering much of such a key. Then those
    whose name fits a key that only numbers its rows: a `sort_order`, or an
    account number. Not `unread`, whose pairs weren't all looked at."""
    linked = linked | unread
    keys = [k for k in cols if k.numeric and k.low is not None and k.is_key
            and _is_target(k) and k.distinct >= DENSE * _room(k)]
    by_table: dict[str, list] = {}
    counting: dict[tuple, list[Column]] = {}
    for k in cols:
        if k.counts_on and id(k) not in unread:
            counting.setdefault(tuple(k.core), []).append(k)
    rows_of: dict[tuple, list] = {}        # a key's name: the columns it fits
    for x in cols:
        if not x.numeric or x.low is None or x.distinct < MIN_VALUES or \
                id(x) in linked:
            continue
        named = [k for i in range(len(x.core))
                 for k in counting.get(tuple(x.core[i:]), ())
                 if k.table is not x.table and k.low <= x.low and x.high <= k.high
                 and x.distinct <= k.distinct and names_fit(x, k)]
        if named:
            rows_of.setdefault(tuple(named[0].core), []).append(
                (x.is_key, x, len(named), F.ROW_NUMBERS))
        if named or _own_key(x) or x.counts_on:
            continue
        named = idish(x.name)
        if not named and _plural_name(x.name):
            continue
        fits = [k for k in keys if k.table is not x.table and k.low <= x.low
                and x.high <= k.high
                and (named or x.distinct >= PART_COVERS * k.distinct)]
        if fits:
            by_table.setdefault(x.table.name, []).append(
                (not named, x, len(fits), F.VALUES_ONLY))
    for rows in (*by_table.values(), *rows_of.values()):
        rows.sort(key=lambda r: r[0])
        found.cant_tell += [{"table": x.table.name, "column": x.name,
                             "keys_that_fit": n, "why": why}
                            for _, x, n, why in rows[:CANT_TELL]]
        found.cant_tell_more += max(0, len(rows) - CANT_TELL)


def _said_elsewhere(links: list[dict]) -> list[dict]:
    """Without a pair found twice, and two of one name that both point at
    the same key. A limit that puts some of the work off to a later run can
    leave these."""
    once = {_ends_of(link): link for link in reversed(links)
            if link["source"] != "declared"}
    links = [link for link in links if link["source"] == "declared" or
             once[_ends_of(link)] is link]
    keys: dict[tuple, set] = {}
    for link in links:
        if link["kind"] != "no key":
            a, b = _ends_of(link)
            keys.setdefault(a, set()).add(b)
    return [link for link in links if link["kind"] != "no key" or not
            set.intersection(*(keys.get(e, set()) for e in _ends_of(link)))]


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
    got = ask.match(a.table, [a.name], b.table, [b.name])
    if not got.pairs or max(got.a.share, got.b.share) < OVERLAP:
        return None
    return ask.link(a.table, [a.name], b.table, [b.name], got, source="measured",
                    kind="no key", why=[why])


def _try(work: list[tuple], make, linked: set, ask: _Asker, tried: set,
         compared: list) -> list[dict]:
    """The links of one table's columns, the likeliest others first. `work`:
    [(column, its others)]; `tried`: pairs an earlier round or run did;
    `compared` gets the names of this one's."""
    out = []
    for x, others in work:
        others = [o for o in others if (id(x), id(o[0])) in tried or
                  frozenset((id(x), id(o[0]))) not in linked]
        for n, (k, why, _guess) in enumerate(others):
            if (id(x), id(k)) in tried:
                continue
            try:
                if n >= MAX_TRIES:
                    raise _Failed("too many")
                link = make(x, k, why, ask)
            except _Failed as exc:
                stop = exc.why["reason"] in ("too many", *F.LIMITS)
                ask.found.missed.append(
                    {"what": "links", "table": x.table.name, "columns": [x.name],
                     "count": sum((id(x), id(o[0])) not in tried
                                  for o in others[n:]), **exc.why} if stop else
                    {"what": "link", "table": x.table.name, "columns": [x.name],
                     "to": k.table.name, "to_columns": [k.name], **exc.why})
                if stop:
                    break
                link = None
            ask.worked()
            compared.append([x.name, k.table.name, k.name])
            if link:
                out.append(link)
                linked.add(frozenset((id(x), id(k))))
    return out


def _ends_of(link: dict) -> tuple:
    return tuple((link[e]["table"], *link[e]["columns"]) for e in ("from", "to"))


def _keep_whole(piece: dict) -> dict:
    """A piece a limit cut short, without what isn't whole: that is done
    again."""
    late = [m for m in piece["not_checked"] if m["reason"] in F.LIMITS]
    again = {((m["table"], *m["columns"]), (m["to"], *m["to_columns"]))
             for m in late if m["what"] == "rows per value"}
    # What is left of a column's pairs ("links") is counted again.
    out = {**piece, "not_checked": [m for m in piece["not_checked"]
                                    if m not in late and m["what"] != "links"]}
    for name in ("links", "near_copies", "link_candidates"):
        if name in piece:
            out[name] = [x for x in piece[name] if not F.limited({name: [x]})
                         and not (name != "near_copies" and _ends_of(x) in again)]
    if "tried" in piece:
        # A link can be stored the other way round.
        again = {frozenset(ends) for ends in again}
        out["tried"] = [p for p in piece["tried"] if frozenset((
            tuple(p[:2]) if len(p) == 4 else (piece["name"], p[0]),
            tuple(p[-2:]))) not in again]
    return out


def _guess(x: Column, k: Column, why: str | None) -> tuple[float, float] | None:
    """About the share of x's values in `k`, and back, when that is worth a
    query; from the sketches, else the most the counts allow."""
    if not x.distinct or not k.distinct or x.low is not None and k.low is not None \
            and (x.low > k.high or x.high < k.low):
        return None
    most = min(x.distinct, k.distinct)
    part = _estimate(x, set(x.sketch or ()), k)
    if part is None:
        if why in (None, PART_WHY):
            return None
        part = 1.0
    share, back = part * most / x.distinct, part * most / k.distinct
    return (share, back) if _worth(x, k, why, share, part * most) else None


def _worth(x: Column, k: Column, why: str | None, share: float, met: float,
           chance: float | None = None) -> bool:
    """Whether there is something to a pair under the bar: the names fit and
    some values are found, or most are, more than by accident."""
    if not _enough(why, share, met):
        return False
    if why not in (None, PART_WHY):
        return True
    chance = k.distinct / _room(k) if chance is None else chance
    return chance <= MAX_CHANCE and _evidence(x.distinct, share, chance) >= EVIDENCE


def _enough(why: str | None, share: float, met: float) -> bool:
    return met >= SOME_VALUES and share >= (
        MOST_SHARE if why in (None, PART_WHY) else SOME_SHARE)


def _candidates(cols: list[Column], others: _Others, same_name, linked: set,
                known, join, end, ask: _Asker, was: dict) -> dict:
    """The likeliest pairs that are no link, each compared in the database,
    and how many more there may be. `known(x, k)`: what is found already
    joins the two; `join(x, k)` adds to that; `end(c)`: the column or its
    group. Within a number of queries that only
    the number of tables sets, so that a build cut short ends with the same
    ones, unless it couldn't read every sketch; `was`: what it did."""
    pairs: dict[frozenset, tuple] = {}
    has_link = set().union(*linked)
    for x in cols:
        named = {n: why for n, why in others.named(x).items()}
        held = {n for h in (x.sketch or ())[:PROBES] for n in others.holding.get(h, ())}
        at = [(others.targets[n], named.get(n)) for n in sorted({*named, *held})
              if others.targets[n] is not x]
        at = others.best([(k, why) for k, why in at if _comparable(x, k)
                          and k.table is not x.table and k.is_key and not k.counts_on], x)
        for k, why in [*at, *((k, why) for k, why, *_ in same_name(x))]:
            ends = frozenset((id(x), id(k)))
            if ends in linked or known(x, k) or why == "same name" and \
                    x.numeric and not idish(x.name) and not _named_key(k):
                continue        # `amount` and `amount`: any numbers
            if why is None and id(x) in has_link:
                continue        # it has a link: the values alone add nothing
            got = _guess(x, k, why)
            rank = got and (why is None or why == PART_WHY, not k.is_key,
                            why == "same name", -round(got[0], 2),
                            -round(got[1], 2), x.table.name, x.name, k.table.name, k.name)
            if rank and (ends not in pairs or rank < pairs[ends][0]):
                pairs[ends] = (rank, x, k, why)
    before = {_ends_of(link): link for link in was.get("link_candidates", ())}
    done = {tuple(p) for p in was.get("tried", ())}
    out, more, tried = [], 0, []
    count: dict = {}
    left = max(CANDIDATE_QUERIES, CANDIDATE_COST * len({c.table.name for c in cols}))
    todo = sorted(pairs.values(), key=lambda p: p[0])
    for n, (_rank, x, k, why) in enumerate(todo):
        if known(x, k):
            continue            # both may point at one key: joined through it
        met = ask.counted(x, k) or ask.both_counted(x, k)
        if met and not _enough(why, met[0] / x.distinct, met[0]):
            continue            # the search for links has asked
        by_name = why not in (None, PART_WHY)
        cost = 3 if by_name else 3 + len(SHIFTS)       # at most
        if max(count.get(x.table.name, 0), count.get(k.table.name, 0)) >= PER_TABLE or \
                max(count.get(id(x), 0), count.get(id(k), 0) // 2) >= PER_COLUMN or \
                cost > left:
            more += 1
            continue
        left -= cost
        names = (x.table.name, x.name, k.table.name, k.name)
        missed = len(ask.found.missed)
        try:
            link = before.get((names[:2], names[2:])) if names in done else \
                _candidate(x, k, why, by_name, ask)
            ask.worked()
            if not F.limited({"not_checked": ask.found.missed[missed:]}):
                del ask.found.missed[missed:]     # its rows per value: no link to warn of
        except _Failed as exc:
            if exc.why["reason"] in F.LIMITS:     # the next run goes on from here
                ask.found.missed.append({"what": "links", "table": x.table.name, "columns":
                                         [x.name], "count": len(todo) - n, **exc.why})
                left = 0
                break
            more += 1
            link = None
        tried.append(list(names))
        if not link:
            continue
        out.append(link)
        join(x, k)
        for at in (x.table.name, k.table.name, id(x), id(k)):
            count[at] = count.get(at, 0) + 1
    _ask_same_names(cols, linked, end, ask, left)
    out.sort(key=lambda c: (c["why"] in (["values"], [PART_WHY]), c["kind"] != "to a key",
                            -c["measured"]["share"], _ends_of(c)))
    return {"link_candidates": out, "link_candidates_more": more, "tried": tried}


def _candidate(x: Column, k: Column, why: str | None, by_name: bool,
               ask: _Asker) -> dict | None:
    got = ask.match(x.table, [x.name], k.table, [k.name])
    if not _worth(x, k, why, got.a.share, got.a.met, None if by_name else
                  ask.chance(x, k, got.a.distinct)):
        return None
    return ask.link(x.table, [x.name], k.table, [k.name], got, source="measured",
                    kind="to a key" if k.is_key else "no key",
                    why=[why or "values"])


def _ask_same_names(cols: list[Column], linked: set, end, ask: _Asker,
                    left: int) -> None:
    """Compares columns of one name that nothing has compared yet, with the
    `left` queries that the candidates didn't need: a reader asks about those
    first. The names in the fewest tables first; not dates, nor numbers that
    are no id and no table's key: those match by accident."""
    by_name: dict[str, list[Column]] = {}
    for c in cols:
        if c.family != DATE:
            by_name.setdefault(c.name.lower(), []).append(c)
    pairs = [(len(same), name, a.table.name, b.table.name, a, b)
             for name, same in by_name.items()
             if idish(name) or any(c.is_key or not c.numeric for c in same)
             for n, a in enumerate(same) for b in same[n + 1:]
             if _comparable(a, b) and end(a) != end(b)
             and frozenset((id(a), id(b))) not in linked
             and (len(same) <= SAME_TABLES or a.is_key or b.is_key)]
    for *_, a, b in sorted(pairs, key=lambda p: p[:4]):
        for x, k in ((a, b), (b, a)):
            if ask.counted(x, k) or ask.counted(k, x) and ask.one_order(a, b):
                continue
            if not left:
                return
            left -= 1
            try:
                ask.match(x.table, [x.name], k.table, [k.name])
                ask.worked()
            except _Failed as exc:
                if exc.why["reason"] in F.LIMITS:
                    return      # their share isn't known, and is said to be so


def _same_names(cols: list[Column], linked: set, end, ask: _Asker) -> list[dict]:
    """For columns of one name that are no link, nor in one group (`end`):
    the share of each one's values that the other has, where the database has
    counted it. A sketch can't say it: two values of one hash needn't be
    equal."""
    at = {(c.table.name, c.name): c for c in cols}
    tables = Counter(c.name.lower() for c in cols)
    pairs = {frozenset(((t, c), (u, d))) for t, c, u, d in ask.met
             if t != u and c.lower() == d.lower() and (t, c) in at and (u, d) in at}
    found = []
    for ends in pairs - linked:
        a, b = (at[e] for e in sorted(ends))
        if end(a) == end(b) or not (met := ask.both_counted(a, b)):
            continue
        try:
            found.append({"column": a.name, "tables": [a.table.name, b.table.name],
                          "share": [_share(n, x.distinct) for n, x in zip(met, (a, b))]})
        except _Failed:
            continue            # changed while it was measured
    return sorted(found, key=lambda s: (
        tables[s["column"].lower()], s["column"].lower(), s["tables"]))[
        :SAME_NAMES * len({c.table.name for c in cols})]


def build(tables: list[Table], foreign_keys, reader: Reader, sql, store: F.Store,
          names: set[str], database: str, pieces: list[dict], old: dict,
          say) -> Found:
    found = Found(digest=_digest([FORMAT] + [
        [t.digest, t.rows, [[n, c.get("nulls"), c.get("distinct")] for n, c in
                            ((t.entry.get("measured") or {}).get("columns")
                             or {}).items()]] for t in tables]))
    done = {(p["kind"], p["name"]): p for p in pieces
            if p["piece"] == "links" and p["digest"] == found.digest}
    if old.get("links_digest") == found.digest and not done and not F.limited(
            {k: old[k] for k in ("links", "near_copies", "not_checked")}):
        for name in ("links", "groups", "near_copies", "cant_tell",
                     "cant_tell_more", "link_candidates", "link_candidates_more",
                     "same_names"):
            setattr(found, name, old[name])
        found.missed = [m for m in old["not_checked"] if m["what"] in LINK_WHATS]
        found.reused = True
        return found
    ask = _Asker(reader, sql, found)
    # Cut short by a limit in an earlier build: this one goes on with them.
    cut = {at: _keep_whole(done.pop(at)) for at in
           [at for at, p in done.items() if p.get("go_on")]}

    def piece(kind: str, name: str, work) -> dict:
        """One piece of work, or what a stopped run saved of it. `work`
        gets what is whole of one an earlier build had to cut."""
        saved = done.get((kind, name))
        ask.fresh = {}
        before, missed = dict(reader.spent), len(found.missed)
        if saved is None:
            was = cut.get((kind, name), {})
            counted = {tuple(c["pair"]): c["met"] for c in was.get("counted", ())}
            ask.met.update(counted)
            if was and "links" in was:
                found.missed += was["not_checked"]
            saved = {"piece": "links", "kind": kind, "name": name,
                     "digest": found.digest, **work(was)}
            saved["not_checked"] = found.missed[missed:]
            saved["counted"] = [{"pair": list(pair), "met": met} for pair, met in
                                {**counted, **ask.fresh}.items()]
            saved["read"] = {k: reader.spent[k] - before[k] for k in before}
            store.add_piece(saved, names)
            done[kind, name] = saved
            reader.busy = reader.busy or bool(saved["read"]["queries"])
        else:
            found.missed += saved["not_checked"]
            ask.met.update((tuple(c["pair"]), c["met"]) for c in saved["counted"])
            reader.replay(saved["read"])
        found.links += saved.get("links", [])
        return saved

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

    def was_link(was: dict, d: tuple) -> dict | None:
        a, mine, b, theirs = d
        return next((link for link in was.get("links", ()) if _ends_of(link) == (
            (a.name, *mine), (b.name, *theirs))), None)
    # The surest links first, then what comparing columns takes, up to its
    # share: a limit that runs out must not leave a database without links.
    links_from: dict[str, int] = {}
    for t in tables:
        if t.name in declared:
            got = piece("declared", t.name, lambda was: {"links": [
                was_link(was, d) or _declared_link(*d, ask)
                for d in declared[t.name]]})
            links_from[t.name] = len(got["links"])
    reader.share = COMPARE_SHARE
    found.near_copies = piece("near-copies", database, lambda was: {
        "near_copies": _near_copies(tables, ask, found.missed, {
            tuple(c["tables"]): c for c in was.get("near_copies", ())})})["near_copies"]
    twins = {frozenset(c["tables"]) for c in found.near_copies
             if c["kind"] == KINDS[0]}

    in_group: dict[int, set] = {}      # a column's id: those of its group

    def is_open(a: Column, b: Column) -> bool:
        """Not a link already, nor a second one into a group, nor two that
        only count, nor the same column of two twins, unless both are unique:
        a short and a full list of the same things."""
        return frozenset((id(a), id(b))) not in linked and not (
            points_at.get(id(a), set()) & in_group.get(id(b), set())) and not (
            a.counts_on and b.counts_on) and not (
            a.name.lower() == b.name.lower() and not (a.alone and b.alone)
            and frozenset((a.table.name, b.table.name)) in twins)

    sketched: set[int] = set()

    def sketch(some: list[Column]) -> None:
        for c in some:
            if id(c) in sketched:
                continue
            sketched.add(id(c))
            ask.sketch(c)
            if len(sketched) % 50 == 0:
                say(f"columns compared: {len(sketched):,}")
    ask.keep = max(500, min(SKETCH, ALL_SKETCHES // max(1, len(cols))))
    ask.ranges(cols)
    ask.counting(cols)
    alike = {id(c) for _named, g in _alike(cols) for c in g}
    sketch([c for c in cols if id(c) in alike])
    found.groups = piece("groups", database, lambda was: {
        "groups": _groups(cols, twins, ask, was.get("groups", []))})["groups"]
    others = _Others(cols, is_open)
    groups = [[at[(m["table"], m["column"])] for m in g["columns"]]
              for g in found.groups]
    others.set_groups(groups)
    in_group.update(_peers(groups))
    by_name = _plain_names(cols)

    def same_name(x: Column) -> list[tuple]:
        """Two columns that point at one key are joined through it: saying
        so for every two of them would bury the rest."""
        mine = points_at.get(id(x), set())
        return others.best([(k, "same name") for k in by_name.get(id(x), ())
                            if x.table.name < k.table.name and _comparable(x, k)
                            and is_open(x, k)
                            and not mine & points_at.get(id(k), set())], x)
    used = others.used()
    for x in cols:
        if id(x) in by_name:
            used |= {id(c) for k, _why in same_name(x) for c in (x, k)}
    sketch([c for c in cols if id(c) in used])
    others.note_hashes()
    reader.share = 1.0
    of_table: dict[str, list[Column]] = {}
    for c in cols:
        of_table.setdefault(c.table.name, []).append(c)

    tried: set[tuple] = set()          # (a column's id, its key's)

    def look(kind: str, what, make, title: str) -> None:
        """One piece per table, with its pairs worked out only then."""
        for t in tables:
            best = kind == "best names"     # worked out again: fills `tried`
            work = [] if (kind, t.name) in done and not best else [
                (x, keep) for x in of_table.get(t.name, ()) if (keep := what(x))]
            if not work and not {(kind, t.name)} & (done.keys() | cut.keys()):
                continue
            # Links found before it was cut: the rest goes on without them.
            note(cut.get((kind, t.name), {}).get("links", []))

            def more(was: dict) -> dict:
                pairs = was.get("tried", [])
                links = _try(work, make, linked, ask, (set() if best else tried) | {
                    (id(at[t.name, a]), id(at[b, c])) for a, b, c in pairs},
                    compared := list(pairs))
                return {"links": was.get("links", []) + links, "tried": compared}
            got = piece(kind, t.name, more)
            if best:
                tried.update((id(x), id(k)) for x, [(k, *_)] in work)
            note(got["links"])
            links_from[t.name] = links_from.get(t.name, 0) + len(got["links"])
            say(f"{title} from {F.shown(t.name)}: {links_from[t.name]:,} so far")
    look("best names", others.best_named, _key_link, "links by name")
    look("to a key", lambda x: _sift(
        x, others.of(x), lambda why: NAMED_SHARE if why else VALUES_SHARE),
        _key_link, "links")
    look("no key", lambda x: _sift(x, same_name(x), lambda why: OVERLAP), _plain_link,
         "links, with those without a key,")
    linked_before = found.links
    ends = {at: n for n, g in enumerate(found.groups) for at in (
        (m["table"], m["column"]) for m in g["columns"])}
    joined: dict = {}                  # a column or group: what it is linked to

    def end(c: Column):
        return ends.get((c.table.name, c.name), id(c))

    def join(a: Column, b: Column) -> None:
        joined.setdefault(end(a), set()).add(end(b))
        joined.setdefault(end(b), set()).add(end(a))
    by_id = {id(c): c for c in cols}
    for pair in linked:
        join(*(by_id[i] for i in (*pair, *pair)[:2]))

    def known(x: Column, k: Column) -> bool:
        """Linked, in one group, or both linked to the same column."""
        a, b = end(x), end(k)
        return a == b or b in joined.get(a, ()) or bool(
            joined.get(a, set()) & joined.get(b, set())) or frozenset(
            (x.table.name, k.table.name)) in twins and x.name.lower() == k.name.lower()
    # After a limit what is left may still be links: they come first.
    unfinished = found.unsure or F.limited({"not_checked": found.missed})
    got = piece("candidates", database, lambda was: {
        "link_candidates": [], "link_candidates_more": 0} if unfinished else
        _candidates(cols, others, same_name, linked, known, join, end, ask, was))
    found.link_candidates = got["link_candidates"]
    found.link_candidates_more = got["link_candidates_more"]
    # What wasn't compared may have more than its values to go by.
    left = {id(at[(m["table"], m["columns"][0])]) for m in found.missed
            if m["what"] == "links" and m["reason"] != "too many"}
    found.links = _without_detours(_said_elsewhere(found.links), found.groups)
    _cant_tell(cols, {id(at[(link[e]["table"], c)]) for link in linked_before
                      for e in ("from", "to") for c in link[e]["columns"]
                      if (link[e]["table"], c) in at} | others.group_of.keys(),
               left, found)
    found.links.sort(key=lambda x: (x["from"]["table"], x["from"]["columns"],
                                    x["to"]["table"], x["to"]["columns"]))
    # After a limit on queries there can be fewer.
    found.same_names = _same_names(cols, {frozenset(_ends_of(x)) for x in found.links},
                                   end, ask)
    # All of a table's, when one was cut: what the first left for later, the
    # others took as compared.
    late_tables = {p["name"] for p in done.values() if p is not got and F.limited(p)}
    if late_tables or found.unsure or F.limited(got):
        # Links found before the groups were all known could be others then.
        keep = ("declared", "near-copies") if found.unsure else \
            ("declared", "near-copies", "groups") if F.limited(
                done["groups", database]) else None
        found.to_go_on = [
            {**p, "go_on": p is got or p["name"] in late_tables,
             "read": {"queries": 0, "rows": 0}}
            for p in done.values() if not (p is got and unfinished)
            and (keep is None or p["kind"] in keep)]
    return found
