"""`truequery init --from-db NAME --measure`: facts about a database from
its rows, into the facts store (`facts.py`).

Per table: rows, NULLs, distinct values, short value lists, first and last
dates, and which columns (or pairs) are unique. Between tables: links,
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
import functools
import hashlib
import ipaddress
import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal

from truequery import contract_v2
from truequery import facts as F
from truequery import initfrom as IF
from truequery import project as P
from truequery import resultcheck as RC
from truequery import settings
from truequery import shellarg as SA
from truequery.adapters import errors
from truequery.measuresql import DATE, DIALECTS, NUMBER, OTHER, TEXT
from truequery.resultcheck import MAX_TIMEOUT_MS

# The limits: an overnight build at most, at the one to five million rows a
# second a database reads for such queries. Tables may use the first share
# of it, what is needed to compare columns the next: the rest is for links.
MAX_QUERIES = 50_000
MAX_ROWS = 10_000_000_000
TABLE_SHARE = 0.6
COMPARE_SHARE = 0.8
TIMEOUT_MS = MAX_TIMEOUT_MS       # per query: the adapters' own limit
GIVE_UP_AFTER = 3                 # timeouts in one table, then its rest is skipped

BATCH_COLUMNS = 20                # columns per scan, at most
BATCH_ROWS = 2_000_000            # fewer columns per scan on larger tables
MIN_KEY_ROWS = 20                 # fewer rows can be unique by accident
MAX_KEY_LENGTH = 100              # a longer text is prose, not a key
MAX_PAIR_TRIES = 15               # pairs tried as a two-column key, per table
MAX_PAIR_KEYS = 3                 # found, then no more are tried
MIN_REPEATS = 3                   # repeats expected if a pair were unrelated

NAMES_SHOWN = 5                   # columns with a list, in the summary

FORMAT = 3                        # change it to measure everything again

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
    broke it. `spent` counts against the limits: this build, the parts of
    it a stopped run did too. `ran` is what this run did. `busy`: something
    else was measured before, so what doesn't fit may fit the next run."""

    def __init__(self, connect) -> None:
        self._connect = connect
        self.adapter = connect()
        self.spent = {"queries": 0, "rows": 0}
        self.ran = {"queries": 0, "rows": 0}
        self.share = 1.0
        self.busy = False

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.adapter.close()

    def afford(self, rows: int, queries: int = 1) -> bool:
        return (self.spent["queries"] + queries <= MAX_QUERIES * self.share
                and self.spent["rows"] + rows <= MAX_ROWS * self.share)

    def limit(self, rows: int) -> dict:
        """Why `afford(rows)` said no."""
        queries = self.spent["queries"] + 1 > MAX_QUERIES * self.share
        if rows > MAX_ROWS * self.share or not self.busy:
            return {"reason": F.TOO_LARGE}
        return {"reason": "query limit" if queries else "row limit"}

    def charge(self, rows: int, queries: int = 1) -> None:
        self.spent["queries"] += queries
        self.spent["rows"] += rows

    def replay(self, read: dict) -> None:
        """Charge what a stopped run of this build did."""
        self.charge(read["rows"], read["queries"])
        self.busy = self.busy or bool(read["queries"])

    def rows(self, sql: str, cost: int, *, max_rows: int = 1,
             charge: bool = True) -> tuple:
        """The query's rows; `cost` is how many rows of tables it reads."""
        if charge:
            if not self.afford(cost):
                raise _Failed(self.limit(cost)["reason"])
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

    def one(self, query, cost: int, *, charge: bool = True) -> dict:
        """A `measuresql.Query`'s only row, as {name: cell}."""
        [cells] = self.rows(query.sql, cost, charge=charge)
        return dict(zip(query.names, cells, strict=True))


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
    generated: set[str] = field(default_factory=set)   # the database computes them
    missed: list[dict] = field(default_factory=list)   # not_checked entries

    def forget(self) -> None:
        """Back to what the catalog says."""
        self.entry = declared_entry(self.meta, self.is_view, self.generated)
        self.missed = []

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

@functools.lru_cache(maxsize=100_000)
def words(name: str) -> tuple[str, ...]:
    """The name's words, lower case, singular: `OrderItems` and
    `order_items` both give order, item, and `SKUCode` gives sku, code."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    spaced = re.sub(r"([A-Z])([A-Z][a-z])", r"\1 \2", spaced)
    return tuple(_singular(w) for w in re.findall(r"[^\W_]+", spaced.lower()))


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "xes", "ches", "shes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


# A number about many rows, not one that names a row.
COUNT_WORDS = frozenset({"count", "cnt", "qty", "quantity", "total", "sum", "amount",
                         "amt", "avg", "average", "mean", "min", "max", "minimum",
                         "maximum", "median", "pct", "percent", "rate", "ratio", "nb"})


@functools.lru_cache(maxsize=100_000)
def counts(name: str) -> bool:
    """`num_orders`, `no_of_items`, `total_customer`: a count, not a number
    that names one. Not with an id word after it: `max_order_id`."""
    parts = words(name)
    return len(parts) > 1 and (
        parts[0] in COUNT_WORDS or parts[0] in ("no", "nr", "num", "number")) and \
        not ID_WORDS & set(parts[1:])


def idish(name: str) -> bool:
    parts = words(name)
    if counts(name):
        return False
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


# What `initfrom` looks for in a new contract, and more: here a miss is
# kept on disk. Secrets get the same treatment as personal data.
_SECRET_WORDS = frozenset({"password", "passwd", "pwd", "passphrase", "passcode",
                           "secret", "token", "credential", "salt", "otp", "pin",
                           "cvv", "cvc", "apikey", "pw", "cookie"})
_SECRET_KEYS = frozenset({"api", "private", "access", "auth", "encryption",
                          "signing"})
_PRIVATE_WORDS = frozenset({"ip", "mrn", "nino", "sin", "born", "nickname"})
_PRIVATE_ALONE = frozenset({"first", "last", "middle", "maiden", "given",
                            "session", "pass", "auth"})
_ACCOUNT_WORDS = frozenset({"card", "cc", "account", "acct", "pan"})
_NUMBER_WORDS = frozenset({"no", "nr", "num", "number"})

# Anywhere in a cell.
_EMAIL = re.compile(r"[^\s@<>\"'(),;:=]+@[^\s@]+\.[A-Za-z]{2,}")
_SECRET_VALUE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:sk|pk|rk)[-_](?:live|test|proj|ant)[-_]\w|"
    r"gh[pousr]_\w|github_pat_|xox[a-z]-|AKIA\w|ASIA[A-Z0-9]{12}|AIza\w|"
    r"hf_[A-Za-z0-9]{16}|eyJ[\w-]+\.|glpat-|ssh-(?:rsa|dss|ed25519)\s|"
    r"\$2[aby]\$)|-----BEGIN |\w+://[^/\s:@]*:[^@\s]+@|hooks\.slack\.com/|"
    r"(?i:\bbearer\s+\S{6}|(?:password|passwd|pwd|passphrase|secret|token|"
    r"api_?key|access_?key)[\"']?\s*[=:]\s*\S)")
_ADDRESS = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_PHONE = re.compile(r"(?<![\w.])\+?\d[\d\s().-]{7,}\d(?![\w.])")
# Without a country code: 555-123-4567, (555) 123 4567, 0171 555 1234.
_LOCAL_PHONE = re.compile(
    r"(?<![\w.-])(?:\(\d{2,5}\) ?|\d{3}[ .-])\d{3}[ .-]?\d{4}(?![\w-])|"
    r"(?<![\w.-])\(?0[1-9]\d{1,3}\)?[ /-]\d{3,4}(?:[ -]?\d{2,4}){1,3}(?![\w-])|"
    r"(?<![\w.-])0[1-9]\d{8,9}(?![\w-])")
_TEN_DIGITS = re.compile(r"\s*1?[2-9]\d\d[2-9]\d{6}\s*")     # 5552234567
_SOCIAL_SECURITY = re.compile(
    r"(?<![\w-])(?!000|666|9)\d{3}-(?!00)\d\d-(?!0000)\d{4}(?![\w-])")
_IBAN = re.compile(r"(?<![A-Z0-9])[A-Z]{2}\d\d(?: ?[A-Z0-9]){11,30}(?![A-Z0-9])")
_IPV6 = re.compile(r"(?<![\w:.])[0-9A-Fa-f:]*:[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*(?![\w:])")
_CARD = re.compile(r"(?<!\d)[2-6](?:[ -]?\d){13,18}(?!\d)")
PROSE = 40                        # a longer cell with spaces is prose


def personal_by_name(column) -> str | None:
    parts = words(column.name)
    has = set(parts)
    secret = _SECRET_WORDS & has or (
        {"key", "code"} & has and _SECRET_KEYS & has)
    private = _PRIVATE_WORDS & has or len(parts) == 1 and _PRIVATE_ALONE & has \
        or _ACCOUNT_WORDS & has and _NUMBER_WORDS & has
    if private and not IF.NOT_PERSONAL_LAST & {parts[-1]}:
        return "by its name"
    return "by its name" if secret or IF.is_pii_name(column.name) else \
        IF.personal_data_reason(column.name, "string", [])


def _personal_by_values(column, values: list) -> str | None:
    """One email address among status words is one too many."""
    texts = [v for v in values if isinstance(v, str)]
    for why, found in (
            ("its values look like email addresses", _EMAIL.search),
            ("its values look like passwords or keys", _SECRET_VALUE.search),
            ("its values look like network addresses", _ADDRESS.search),
            ("its values look like network addresses", _ipv6_inside),
            ("its values look like account or identity numbers",
             _SOCIAL_SECURITY.search),
            ("its values look like account or identity numbers", _iban_inside),
            ("its values look like phone numbers", _LOCAL_PHONE.search),
            ("its values look like phone numbers", _phone_inside)):
        if any(map(found, texts)):
            return why
    # Ten digits alone can be any number: most of them have to fit.
    if texts and sum(map(bool, map(_TEN_DIGITS.fullmatch, texts))) * 2 >= len(texts):
        return "its values look like phone numbers"
    if any(map(_card_inside, values)):
        return "its values look like card numbers"
    why = IF.personal_data_reason(column.name, "string", texts)
    if not why and any(len(v) > PROSE and " " in v.strip() for v in texts):
        why = F.LONG_TEXT
    return why


def _phone_inside(text: str) -> bool:
    return any(9 <= sum(c.isdigit() for c in m) <= 15
               and not re.search(r"\d{4}-\d\d-\d\d", m)
               for m in _PHONE.findall(text)) and any(c.isalpha() for c in text)


def _ipv6_inside(text: str) -> bool:
    for m in _IPV6.findall(text):
        with contextlib.suppress(ValueError):
            if ipaddress.IPv6Address(m.rstrip(".")) and m.strip(":."):
                return True
    return False


def _iban_inside(text: str) -> bool:
    """An international bank account number: its two check digits fit."""
    for m in _IBAN.findall(text.upper()):
        blocks = m.split(" ")           # the next words can look like more of it
        for n in range(len(blocks), 0, -1):
            part = "".join(blocks[:n])
            if 15 <= len(part) <= 34 and int("".join(
                    str(int(c, 36)) for c in part[4:] + part[:4])) % 97 == 1:
                return True
    return False


def _card_inside(value) -> bool:
    """A payment card's length, first digit and check digit."""
    for m in _CARD.findall(str(value)):
        digits = [int(c) for c in reversed(m) if c.isdigit()]
        if not (sum(digits[::2]) + sum(sum(divmod(2 * d, 10))
                                       for d in digits[1::2])) % 10:
            return True
    return False


def _native(column) -> str:
    """The declared type without an ENUM's or SET's list: those are values."""
    text = column.native_type
    return text.split("(", 1)[0] if text.lower().startswith(("enum", "set")) else text


def declared_entry(meta, is_view: bool, generated=frozenset()) -> dict:
    there = {c.name for c in meta.columns}
    keys = [list(k) for k in ((meta.primary_key,) if meta.primary_key else ())]
    keys += [list(k) for k in meta.unique_keys if list(k) not in keys]
    keys = [k for k in keys if there.issuperset(k)]   # a hidden column's key
    return {"type": "view" if is_view else "table", "declared": {
        "columns": {c.name: {"type": c.logical_type, "native": _native(c),
                             "nullable": c.nullable,
                             **({"generated": True} if c.name in generated else {})}
                    for c in meta.columns},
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
        # Computed columns last: one can repeat any other of the table.
        for name in sorted(columns, key=lambda n: n in t.generated):
            col = columns[name]
            why = (F.MARKED if F.is_marked(name, private) else None) or \
                personal_by_name(by_name[name]) or (
                    "its values look like card numbers" if any(
                        _card_inside(col[e]) for e in ("min", "max") if e in col)
                    else None) or (F.COMPUTED if name in t.generated and any(
                        "personal" in c for c in columns.values()) else None)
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
                    raise _Failed("skipped after timeouts")
                got = reader.rows(sql.values(t.sql_name, name, t.families[name]),
                                  rows, max_rows=F.MAX_VALUES + 1)
                _keep_values(col, by_name[name], [v for (v,) in got])
            except _Failed as exc:
                timeouts += exc.why["reason"] == "timed out"
                t.missed.append({"what": "columns", "table": t.name,
                                 "columns": [name], **exc.why})
        measured["keys"] = _keys(t, rows, reader, sql, columns)
        for name, col in columns.items():
            if 0 < col.get("nulls", 0) <= rows - MIN_KEY_ROWS and \
                    col.get("distinct") == rows - col["nulls"] and \
                    joinable(t.families[name], col):
                col["unique_where_filled"] = True
    t.entry["read"] = {k: reader.spent[k] - before[k] for k in before}


def _drop_values(col: dict) -> None:
    for name in F.VALUE_FIELDS:
        col.pop(name, None)


def _keep_values(col: dict, column, cells: list) -> None:
    listed = [_plain(v) for v in cells]
    if any(v is None for v in listed):
        raise _Failed("not text")                    # bytes
    if len(listed) != col["distinct"]:
        raise _Failed("counts don't add up")         # the table changed meanwhile
    why = _personal_by_values(column, listed)
    if why:
        col["personal"] = why
        _drop_values(col)
        return
    cut = [v for v in listed if isinstance(v, str) and len(v) > F.MAX_VALUE_CHARS]
    if len(set(listed)) < len(listed) - len(cut):
        raise _Failed("not text")    # cut at a NUL character: two read as one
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
                    raise _Failed("skipped after timeouts")
                cells = reader.one(sql.column_facts(t.sql_name, part), rows)
            except _Failed as exc:
                timeouts += exc.why["reason"] == "timed out"
                if len(part) > 1 and exc.why["reason"] not in \
                        (*F.LIMITS, F.TOO_LARGE) \
                        and timeouts < GIVE_UP_AFTER:
                    todo = [[c] for c in part] + todo   # one bad column
                    continue
                for name, _family in part:
                    columns[name] = {"not_measured": exc.why}
                continue
            for name, family in part:
                columns[name] = _one_column(name, family, cells)


def _one_column(name: str, family: str, cells: dict) -> dict:
    """`cells` as `column_facts` names them."""
    col = {"nulls": cells["rows"] - cells[name, "filled"]}
    if family == OTHER:
        return col
    col["distinct"] = cells[name, "distinct"]
    if family == TEXT:
        col["max_length"] = int(cells[name, "longest"] or 0)
        col["digits"] = bool(col["distinct"]) and not cells[name, "not digits"]
    else:
        for which in ("min", "max"):
            edge = _edge(cells[name, which])
            if edge is not None:
                col[which] = edge
    if family == NUMBER:
        col["whole"] = bool(col["distinct"]) and not cells[name, "fractions"]
    return col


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
            if reader.one(sql.distinct_rows(t.sql_name, [a, b]),
                          rows)["rows"] == rows:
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
    stuck: bool = False          # a limit, and nothing that wasn't known


def private_columns(root: str, connections: dict, target: F.Target, name: str
                    ) -> dict[str, set[str]]:
    """{table name: columns, lower case} the project's contracts mark `pii`.
    Marks that can't be relied on could mean any column of any table, so they
    stop the build before it stores a value. What an earlier build stored
    stays: the message says so, and how to delete it (`name`: the
    connection)."""
    marks, problem = contract_marks(root, connections, target)
    if problem:
        stored = F.Store(target.id, target.root).files()[0]
        earlier = "" if not {F.FACTS, F.PROGRESS} & set(stored) else (
            ". An earlier build's file is still there: no value from it is shown until "
            f"this is fixed, and `truequery facts forget --connection {SA.arg(name) or '<connection>'}` deletes it")
        raise F.FactsError(f"TrueQuery can't tell which columns to leave out: {problem}. "
                           f"Nothing was measured{earlier}")
    return marks


def contract_marks(root: str, connections: dict, target: F.Target
                   ) -> tuple[dict[str, set[str]], str]:
    """(`private_columns`, or why they can't be told). A mark means what it
    means everywhere (`contract_v2.pii_marks`), also in a contract that
    isn't used, and whatever the contract calls the connection, unless that
    surely is another database. A contract with a mistake that says anything
    about pii speaks for every table: the mistake can be in the line that
    names its own."""
    contracts, problems = P.load_contracts_reporting(root)
    if unreliable := RC.marks_unreadable(contracts):
        said = [p for p in problems if p.startswith(tuple(unreliable))]
        return {}, RC.unreliable(contracts) + "".join(f" ({p})" for p in said[:1])
    out: dict[str, set[str]] = {}
    for contract in (*contracts.values(), *contracts.left_out):
        loc = contract.get("location")
        marked = contract_v2.pii_marks(contract)[0]
        if not marked or _elsewhere(root, connections, loc.get("connection") if isinstance(
                loc, dict) else None, target):
            continue
        for name in contract_v2.dataset_names(contract) or {F.EVERY_TABLE}:
            out.setdefault(name, set()).update(marked)
    return out, ""


def _elsewhere(root: str, connections: dict, name, target: F.Target) -> bool:
    """Whether connection `name` surely is another database than `target`.
    Two MySQL connections can reach one database under another host name or
    user, so there the table and column names decide."""
    spec = connections.get(name) if isinstance(name, str) else None
    if not isinstance(spec, dict):
        return False
    if spec.get("kind") != target.kind:
        return True
    if target.kind != "sqlite":
        return False
    try:
        return F.resolve(root, name, connections, must_exist=False).id != target.id
    except F.FactsError:
        return False


def _tables(metas, details, sql, schema: str) -> list[Table]:
    out = []
    for meta in sorted(metas, key=lambda m: m.relation):
        is_view = meta.relation in details.views
        generated = {c for r, c in details.generated if r == meta.relation}
        entry = declared_entry(meta, is_view, generated)
        fks = [[list(k.columns), k.to_relation, list(k.to_columns)]
               for k in details.foreign_keys if k.relation == meta.relation]
        # relation is schema.table; either may hold a dot
        bare = meta.relation[len(schema) + 1:]
        out.append(Table(
            meta=meta, bare=bare, is_view=is_view, entry=entry, generated=generated,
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


def prepare(store: F.Store, target: F.Target, values: bool | None,
            private: dict, say) -> tuple[bool, dict]:
    """(store values?, every marked column), after removing what may not
    stay. With the lock held. What the person's config turned off isn't
    remembered as a choice about this database."""
    if values:
        F.refuse_values()
    store.remove_leftovers()
    off = settings.facts_values_off()
    keep, note = F.choose_values(store.meta(), values, store.meta_lost())
    if note and not off:
        say(note)
    if store.drop_values() if off or not keep else store.drop_ranges():
        say(F.REMOVED if off or not keep else F.REMOVED_RANGES)
    store.set_meta(kind=target.kind, database=target.database, values=keep,
                   connection_id=target.connection_id)
    return keep and not off, store.mark(private)


def build(target: F.Target, connect, *, wanted: list[str] | None = None,
          values: bool | None = None, fresh: bool = False,
          private: dict[str, set[str]] | None = None, say=lambda line: None
          ) -> Result:
    """Measure and store. `connect()` opens the adapter; `wanted` are the
    `--tables` (None: all); `say` gets one line per table."""
    store = F.Store(target.id, target.root)
    with store.lock():
        keep, private = prepare(store, target, values, private or {}, say)
        if fresh:
            store.remove(F.PROGRESS)
            # Kept until each is measured, so a stopped --fresh build
            # doesn't go on from the old facts of these tables.
            again = set(store.meta().get("fresh") or ())
            store.set_meta(fresh=["*"] if wanted is None or "*" in again else
                           sorted(again | {w.lower() for w in wanted}))
        started = time.monotonic()
        reader = Reader(connect)
        try:
            return _build(store, target, reader, wanted, keep, private, say,
                          started)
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
    store.set_meta(tables=sum(not t.is_view for t in tables))
    asked = None if wanted is None else {w.lower() for w in wanted}
    redo = set(store.meta().get("fresh") or ())
    old, pieces, began = store.facts(), store.pieces(), _now()
    renewed = {p["name"] for p in pieces if p["piece"] == "table"}
    reused = _reuse(tables, pieces, old, values, lambda t: bool(
        redo & {"*", *t.spelled}) and (asked is None or bool(asked & t.spelled)))
    # --fresh tables this run wasn't asked for: still to be done.
    later = sorted(t.name.lower() for t in tables
                   if redo & {"*", *t.spelled} and t.name not in renewed
                   and not t.is_view and not (asked is None or asked & t.spelled))

    # Rows first: tables with few rows go first, so a limit that is reached
    # has covered the most tables.
    counted, changed, counting = [], 0, {"queries": 0, "rows": 0}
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
                rows = reader.one(sql.count(t.sql_name), 0, charge=False)["rows"]
            except _Failed as exc:
                if t not in reused:     # else its earlier facts stay
                    t.entry["not_measured"] = exc.why
                continue
            reader.ran["rows"] += rows
            counting["queries"] += 1
            counting["rows"] += rows
            if t in reused:
                cut = t.name not in renewed and F.limited(
                    {"table": t.entry, "not_checked": t.missed})
                if rows == t.rows and not cut:
                    continue
                if rows == t.rows:      # kept, should the limit come before it
                    counted.append((rows, t))
                    continue
                reused.remove(t)
                t.forget()
                changed += 1
                say(f"{F.shown(t.name)}: the number of rows changed, so it is "
                    "measured again")
            counted.append((rows, t))
    # What a stopped run of this build did counts too, so it ends at the
    # same point as one that wasn't stopped. An earlier build's doesn't, so
    # the run after a limit goes on. Counting the rows is free: it decides
    # the order.
    for t in reused:
        if t.name in renewed:
            reader.replay(t.entry["read"])
    counted.sort(key=lambda pair: (pair[0], pair[1].name))

    measured = []

    def measure(todo: list, share: float) -> None:
        reader.share = share
        for n, (rows, t) in enumerate(todo, 1):
            if not reader.afford(rows):
                why = reader.limit(rows)
                if t not in reused:
                    t.entry["not_measured"] = why
                say(f"[{n}/{len(todo)}] {F.shown(t.name)}: not measured "
                    f"({F.LIMITS.get(why['reason'], why['reason'])})")
                continue
            if t in reused:
                reused.remove(t)
                t.forget()
            measured.append(t)
            measure_table(t, rows, reader, sql, values,
                          F.marked_columns(private, t.name))
            store.add_piece({"piece": "table", "digest": t.digest, "name": t.name,
                             "values": values, "table": t.entry,
                             "not_checked": t.missed}, names)
            reader.busy = True
            keys = len(t.entry["measured"]["keys"])
            say(f"[{n}/{len(todo)}] {F.shown(t.name)}: {rows:,} rows, "
                f"{F._plural(len(t.meta.columns), 'column')}"
                + (f", {F._plural(keys, 'measured key')}" if keys else ""))
        reader.share = 1.0
    measure(counted, TABLE_SHARE)

    while True:
        links = measurelinks.build(tables, details.foreign_keys, reader, sql, store,
                                   names, target.database, pieces,
                                   {} if redo else old, say)
        # A link's own counts show a table whose rows were edited in place
        # since an earlier run: measure it, and work the links out again.
        edited = [t for t in links.stale if t in reused
                  and (asked is None or asked & t.spelled)]
        if not edited:
            break
        for t in edited:
            say(f"{F.shown(t.name)}: its rows changed since they were "
                "measured, so it is measured again")
            reused.remove(t)
            rows = t.rows
            t.forget()
            measure([(rows, t)], 1.0)
        changed += len(edited)
        pieces = store.pieces()
    doc = {
        "version": F.VERSION, "truequery": __version__, "kind": target.kind,
        "database": target.database, "started": began, "finished": _now(),
        "values": values, "tables": {t.name: t.entry for t in tables},
        "links": links.links, "groups": links.groups,
        "cant_tell": links.cant_tell, "cant_tell_more": links.cant_tell_more,
        "link_candidates": links.link_candidates,
        "link_candidates_more": links.link_candidates_more,
        "same_names": links.same_names,
        "near_copies": links.near_copies,
        "not_checked": [m for t in tables for m in t.missed] + links.missed,
        "read": {k: n + counting[k] for k, n in reader.spent.items()},
        "links_digest": links.digest,
        "digests": {t.name: t.digest for t in tables if t.rows is not None},
    }
    unchanged = not measured and links.reused
    if unchanged and old:
        doc.update({k: old[k] for k in ("started", "finished", "read")})
    store.write_facts(doc, names)
    stuck = not redo and F.limited(doc) and _same(doc, old)
    if links.to_go_on:
        store.write_pieces(links.to_go_on)
    else:
        store.remove(F.PROGRESS)
    store.set_meta(fresh=later, stuck=stuck)
    return Result(doc=doc, path=store.path(F.FACTS), ran=dict(reader.ran),
                  seconds=time.monotonic() - started, reused=len(reused),
                  changed=changed, unchanged=unchanged, stuck=stuck)


def _same(a, b) -> bool:
    """Whether two builds found the same, whenever each was."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(
            k in ("at", "started", "finished", "read") or _same(v, b[k])
            for k, v in a.items())
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return a == b


def _reuse(tables, pieces, old, values, redo) -> list[Table]:
    """Take finished tables from a stopped build, then from the last
    facts file (not one to `redo`: --fresh). Not when the columns, the keys
    or the limits changed, nor for a table measured without values when
    they are wanted."""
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
    return out


def summary(result: Result) -> dict:
    """Counts, places and names of columns. No value."""
    doc = result.doc
    entries = list(doc["tables"].values())
    measured = [e for e in entries if "measured" in e]
    keys = [e for e in measured if e["measured"]["keys"] and not e["declared"]["keys"]]
    missing = F.missing(doc)
    return {
        "database": doc["database"], "tables": len(measured), "views": sum(e["type"] == "view" for e in entries),
        "empty_tables": sum(not e["measured"]["rows"] for e in measured),
        "tables_with_a_declared_key": sum(bool(e["declared"]["keys"]) for e in measured),
        "tables_with_a_measured_key": len(keys),
        "links": len(doc["links"]),
        "links_not_compared": F.pairs_left(doc),
        "links_declared": sum(x["source"] == "declared" for x in doc["links"]),
        "groups": len(doc["groups"]),
        "cant_tell": len(doc["cant_tell"]) + doc["cant_tell_more"],
        "near_copies": sum(c["kind"] == F.NEAR_COPY for c in doc["near_copies"]),
        "cut_down_copies": sum(c["kind"] == F.CUT_DOWN for c in doc["near_copies"]),
        "limit_reached": F.limited(doc), "added_nothing": result.stuck,
        "tables_not_measured": missing["tables"],
        "not_checked": missing["other"] - F.left_out(doc), "left_out": F.left_out(doc),
        "values_stored": doc["values"], "values": _values(doc),
        "seconds": round(result.seconds, 1), "queries": result.ran["queries"],
        "rows_read": result.ran["rows"], "tables_reused": result.reused,
        "tables_changed": result.changed,
        "file": result.path,
    }


def _values(doc: dict) -> dict:
    """What the file has of the data: columns, never a value."""
    off = "" if doc["values"] else settings.facts_values_off() or "--no-values"
    return {**F.values_kept(doc["tables"].values()), "off": off,
            "list_columns": [f"{t}.{c}" for t, entry in doc["tables"].items()
                             for c, col in ((entry.get("measured") or {}).get(
                                 "columns") or {}).items() if "values" in col]}


def _values_lines(kept: dict) -> list[str]:
    if kept["off"]:
        return [f"none in the file ({kept['off']})"]
    lines, names = [], kept["list_columns"]
    has = F.stored_text(kept)
    lines.append(f"in the file: {has}" if has else "none in the file: no column has "
                 f"at most {F.MAX_VALUES} different values, or dates")
    if names:
        more = len(names) - NAMES_SHOWN
        lines.append(f"lists: {', '.join(names[:NAMES_SHOWN])}"
                     + (f" and {more:,} more" if more > 0 else ""))
    if F.kept_out_text(kept):
        lines.append(F.kept_out_text(kept))
    return [*(F.shown(line) for line in lines), F.to_keep_none()]


def summary_lines(name: str, result: Result) -> list[str]:
    s = summary(result)
    n = F._plural
    where = "" if result.doc["kind"] == "sqlite" else \
        f", database {F.shown(s['database'])}"
    lines = [f"measured {name}{where}: {n(s['tables'], 'table')}"
             + (f" ({s['empty_tables']:,} empty)" if s["empty_tables"] else "")
             + (f", {n(s['views'], 'view')} (columns only)" if s["views"] else "")]
    lines.append(f"  keys         {n(s['tables_with_a_declared_key'], 'table')} with "
                 f"a declared key, {s['tables_with_a_measured_key']:,} more with a "
                 "measured one")
    lines.append(f"  links        {s['links']:,} ({s['links_declared']:,} declared, "
                 f"{s['links'] - s['links_declared']:,} measured)")
    if s["links_not_compared"]:
        lines.append(f"               {F.links_left(result.doc)}")
    if s["groups"]:
        lines.append(f"  same values  {n(s['groups'], 'group')} of columns "
                     "holding the same values (any two join)")
    if s["cant_tell"]:
        lines.append(f"  can't tell   {n(s['cant_tell'], 'number column')} may point "
                     "at a key, but its numbers only count (1, 2, 3 or 10, 20, "
                     "30), so any such column fits it (listed in the file)")
    lines.append(f"  near-copies  {F.copies(doc=result.doc)}")
    lines.append(f"  missing      {F.missing_text(result.doc)[0] or 'nothing'}")
    if s["left_out"]:
        lines.append(f"  left out     {F.left_out_text(result.doc)}")
    if s["limit_reached"]:
        lines.append("               " + (
            F.ADDED_NOTHING if s["added_nothing"] else f"{F.GO_ON} (without --fresh)"))
    lines.append(
        f"  read         only the row counts: they and the columns are the same "
        f"as in the build of {result.doc['finished']} (--fresh measures again)"
        if result.unchanged else
        f"  read         {s['queries']:,} queries, {s['rows_read']:,} rows, "
        f"{s['seconds']:,} s" + (f"; {n(s['tables_reused'], 'table')} kept from "
                                 "an earlier run" if s["tables_reused"] else "")
        + (f"; {n(s['tables_changed'], 'table')} measured again (rows changed)"
           if s["tables_changed"] else ""))
    for i, line in enumerate(_values_lines(s["values"])):
        lines.append(("  values       " if not i else " " * 15) + line)
    lines.append(f"  file         {s['file']}")
    lines.append("  remove it    truequery facts forget --connection "
                 + (SA.arg(name) or "<connection>"))
    return lines
