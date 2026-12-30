"""Where measured facts about a database live, and the rules about values.

`truequery init --from-db NAME --measure` fills the store (`measure.py`);
`truequery facts status` and `facts forget` look at it and remove it. The
store is outside every project, in the user's cache folder:

    <cache>/truequery/facts/<id>/facts.json     the interface: one database
    <cache>/truequery/facts/<id>/store.json     the choice about values, state
    <cache>/truequery/facts/<id>/progress.jsonl a build under way, per table
    <cache>/truequery/facts/<id>/lock           held while a build runs

`<id>` is a hash of what the connection resolves to (kind, host, port, user
and database, or a SQLite file's real path), never of the password. So two
projects on one database share facts, and a project reaches only the facts
of a connection it can itself resolve. A cache folder inside the project
is refused.

A fact is `declared` (the catalog says so) or `measured` (from rows: when,
over how many, all of them or not). Nothing here is ever confirmed: only a
person does that, in a contract.

Values from the data can be in the fields `VALUE_FIELDS` lists, and nowhere
else: `check` refuses to write any field it doesn't know, and any text that
is neither a name from the catalog nor one of our own words. While the
person's own config says `facts_values: false` (`settings.facts_values_off`),
nothing is stored in them, and `Store` answers as if nothing were.

Never imported by the static checker. The hooks' and `verify --query`'s
result checks import it lazily, to read a table's measured key, when and
how many rows it was measured over (`keylookup.MeasuredKeys`): only when a
table has no key from a contract, the database or a dbt test, and never a
value field (tests/test_offline_guards.py, tests/test_w3_4_measured_keys.py).
Nothing here connects to a database or loads a driver.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import re
import stat
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from truequery import contract_v2
from truequery import safewrite
from truequery import settings
from truequery import shellarg as SA

VERSION = 1
MAX_VALUES = 50          # distinct values in a list, at most (all or no list)
MAX_VALUE_CHARS = 200    # a longer cell is cut

FACTS, STORE, PROGRESS, LOCK = ("facts.json", "store.json", "progress.jsonl",
                                "lock")
MAP = "map.json"         # `truequery facts map` as worked out from facts.json
_ID = re.compile(r"[0-9a-f]{32}")
_OURS = re.compile(r"(?:facts\.json|store\.json|progress\.jsonl|map\.json)(?:\.\d+\.tmp)?"
                   r"|lock")


class FactsError(Exception):
    """The store can't be used, or a connection can't be resolved. The
    message is safe to show: no values, no connection string."""


class NotSupported(FactsError):
    """Measuring doesn't cover this kind of connection yet."""


# -- what a facts file may hold -------------------------------------------------

def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_value(v) -> bool:
    return isinstance(v, (bool, int, float)) or (
        isinstance(v, str) and len(v) <= MAX_VALUE_CHARS)


def _is_values(v) -> bool:
    return isinstance(v, list) and len(v) <= MAX_VALUES and all(map(_is_value, v))


# The one list of fields that can hold a value from the data. All of them
# are a column's. `strip_values` removes exactly these; `check` refuses
# them where values are off or the column looks personal.
VALUE_FIELDS = {
    "min": _is_value,
    "max": _is_value,
    "values": _is_values,        # every distinct value, or no list
    "values_cut": _is_count,     # how many of them were cut short
}


def keeps_range(type_: str | None) -> bool:
    """Whether the smallest and largest value of a column of this type go
    into the file: only a date's or a timestamp's. The one place that decides
    it: the store leaves out, and removes, what this refuses."""
    return type_ in ("date", "timestamp")


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0


def _is_flag(v) -> bool:
    return isinstance(v, bool)


def _pattern(rx: str):
    compiled = re.compile(rx)
    return lambda v: isinstance(v, str) and bool(compiled.fullmatch(v))


def _word(*words: str):
    return lambda v: v in words


@dataclass(frozen=True)
class _Map:
    """Keys are names from the catalog."""
    of: object


class _Name:
    """A table, column or type name from the catalog."""


_TIME = _pattern(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")
_HEX = _pattern(r"[0-9a-f]{8,64}")
GO_ON = "run the same command again to go on with the rest"
ADDED_NOTHING = ("the last run added nothing: what is left doesn't fit in one "
                 "run, so running again won't help")
# Why something isn't there. `code` is the database's error number.
NOT_ASKED = "not asked for"
# Where a run stops by itself, in words. The next run goes on from there,
# except with what is too large for a whole run.
TOO_LARGE = "too much for one run"
LIMITS = {"query limit": "the limit on queries was reached",
          "row limit": "the limit on rows read was reached"}
REASONS = ("timed out", "skipped after timeouts", "query failed", *LIMITS,
           TOO_LARGE, "too many", "no readable columns", NOT_ASKED, "other schema",
           "no such table", "no such key", "not text", "counts don't add up")
_WHY_NOT = {"reason": _word(*REASONS), "code": _pattern(r"[A-Z0-9_]{1,40}")}
# Why a personal column has no values.
MARKED = "pii: true in a contract"
COMPUTED = "computed by the database, in a table with a personal column"
LONG_TEXT = "long text, which can hold anything"
PERSONAL = ("by its name", "its values look like email addresses",
            "its values look like phone numbers",
            "its values look like people's names",
            "its values look like card numbers",
            "its values look like account or identity numbers",
            "its values look like network addresses",
            "its values look like passwords or keys",
            LONG_TEXT, COMPUTED, MARKED)
_COST = {"queries": _is_count, "rows": _is_count}
_ROWS_PER_VALUE = {"mean": _is_number, "max": _is_count, "repeated": _is_number}
_COLUMN = {
    "nulls": _is_count, "distinct": _is_count, "max_length": _is_count,
    "digits": _is_flag, "whole": _is_flag,
    "personal": _word(*PERSONAL),
    # No value twice, but NULLs: others can point at it, it is no key.
    "unique_where_filled": _is_flag,
    "not_measured": _WHY_NOT, **VALUE_FIELDS,
}
_TABLE = {
    "type": _word("table", "view"),
    "declared": {
        "columns": _Map({"type": _Name, "native": _Name, "nullable": _is_flag,
                         "generated": _is_flag}),     # the database computes it
        "keys": [[_Name]],
    },
    "measured": {
        "at": _TIME, "rows": _is_count, "all_rows": _is_flag,
        "columns": _Map(_COLUMN), "keys": [[_Name]],
    },
    "not_measured": _WHY_NOT, "read": _COST,
}
_RULE = _pattern(r"[a-z0-9_]{1,64}( (text|number|any))?")
_END = {"table": _Name, "columns": [_Name]}
_LINK = {
    "from": _END, "to": _END,
    "source": _word("declared", "measured"),
    "kind": _word("to a key", "unique where filled", "no key"),
    "why": [_word("same name", "named after the table", "refers to its own table",
                  "part of the name", "values")],
    "chance": _is_number,
    "small_table": _is_flag,     # `to` has too few rows to prove a key
    "measured": {"at": _TIME, "all_rows": _is_flag, "share": _is_number,
                 "share_back": _is_number},
    "rows_per_value": {"from": _ROWS_PER_VALUE, "to": _ROWS_PER_VALUE},
    # The rows are those a join gives, over matching values. For a link only
    # where the two sides don't agree on which values are equal (`a`, `A`;
    # 1, `001`); for a candidate wherever a value has several.
    "counted_on_join": _is_flag,
    # Two texts: which each column calls equal. A collation, or what a SQLite
    # column's own values show of it.
    "text_rules": {"from": _RULE, "to": _RULE},
    "not_measured": _WHY_NOT,
}
_NEAR_COPY = {
    # Columns in common, of those in either (`score`) and of the smaller
    # table's (`contained`). The second kind: first table in the second.
    "kind": _word("near-copy", "most of its columns are in"),
    "tables": [_Name], "score": _is_number, "contained": _is_number,
    "columns": [_Name],
    "only_in": [[_Name]], "rows": [_is_count], "dates": [_Name],
    "key": {"columns": [_Name], "share": [_is_number]},
    "source": _word("measured"), "at": _TIME, "not_measured": _WHY_NOT,
}
# Columns holding exactly the same values, unique in at least two tables, of
# one type and one text rule: any two of them join. A link from or to one of
# them holds for the others when all are spelled alike, byte for byte
# (`same_spelling`), or when both ends of the link compare text by one rule.
# Else the third column can tell `a` from `A` where these don't.
_GROUP = {
    "columns": [{"table": _Name, "column": _Name,
                 "rows_per_value": _ROWS_PER_VALUE}],
    "distinct": _is_count, "source": _word("measured"), "at": _TIME,
    "all_rows": _is_flag, "same_spelling": _is_flag,
}
# A number column that may point at a key. Its values would fit this many
# keys whose numbers only count, and any such column fits those, so whether it
# points at one, or which, can't be told. `why`: the keys count 1, 2, 3 and
# the name of the column says nothing; or it fits, but the keys aren't ids,
# and number their rows (a `sort_order` of 1, 2, 3 or 10, 20, 30).
VALUES_ONLY = "only its values say so"
ROW_NUMBERS = "the name fits, but the keys only number their rows"
_CANT_TELL = {"table": _Name, "column": _Name, "keys_that_fit": _is_count,
              "why": _word(VALUES_ONLY, ROW_NUMBERS)}
_NOT_CHECKED = {
    "what": _word("columns", "two-column keys", "links", "link", "rows per value",
                  "near-copies", "groups"),
    "table": _Name, "columns": [_Name], "to": _Name, "to_columns": [_Name],
    "count": _is_count, **_WHY_NOT,
}
_FACTS = {
    "version": _word(VERSION), "truequery": _pattern(r"[0-9a-z.+]{1,30}"),
    "kind": _word("sqlite", "mysql"), "database": _Name,
    "started": _TIME, "finished": _TIME, "values": _is_flag,
    "tables": _Map(_TABLE), "links": [_LINK], "groups": [_GROUP],
    "cant_tell": [_CANT_TELL], "cant_tell_more": _is_count,
    # Pairs of columns that are no link but may be one: for a reader to judge,
    # never used as one. And how many more there are.
    "link_candidates": [_LINK], "link_candidates_more": _is_count,
    # The share of each one's values that the other has, counted by the
    # database, for columns of one name that are no link.
    "same_names": [{"column": _Name, "tables": [_Name], "share": [_is_number]}],
    "near_copies": [_NEAR_COPY],
    "not_checked": [_NOT_CHECKED], "read": _COST, "links_digest": _HEX,
    "digests": _Map(_HEX),
    # `missing`, counted as the file is written
    "missing": {"tables": {r: _is_count for r in REASONS}, "other": _is_count},
}
# One finished piece of a build (a line of progress.jsonl).
_PIECE = {
    "piece": _word("table", "links"),
    "kind": _word("declared", "best names", "to a key", "no key", "near-copies",
                  "groups", "candidates"),
    "link_candidates": [_LINK], "link_candidates_more": _is_count,
    "digest": _HEX, "name": _Name,
    "values": _is_flag, "table": _TABLE, "links": [_LINK],
    "near_copies": [_NEAR_COPY], "groups": [_GROUP],
    "not_checked": [_NOT_CHECKED], "read": _COST,
    # A limit cut it short in an earlier build: the pairs of columns
    # compared so far, as [column, other table, other column].
    "go_on": _is_flag, "tried": [[_Name]],
    # Columns the database compared, as [table, column, table, column], and
    # how many different values of each the other has.
    "counted": [{"pair": [_Name], "met": [_is_count]}],
}


def check(doc: dict, names: set[str] | None, spec=None) -> None:
    """Raise ValueError unless every field is known and no text is
    anything but a catalog name (`names`), one of our words, or a value in
    a `VALUE_FIELDS` field. The message names fields, never content.
    `names=None` (re-writing what was already checked) takes any name."""
    _check(doc, _FACTS if spec is None else spec, names, "facts")


def check_piece(doc: dict, names: set[str] | None) -> None:
    _check(doc, _PIECE, names, "piece")


def _check(node, spec, names, where: str) -> None:
    if isinstance(spec, dict):
        if not isinstance(node, dict):
            raise ValueError(f"{where} isn't a mapping")
        for key, value in node.items():
            if key not in spec:
                raise ValueError(f"{where} has a field the facts store doesn't "
                                 "know; nothing was written. A field that can "
                                 "hold a value belongs in VALUE_FIELDS")
            _check(value, spec[key], names, f"{where}.{key}")
        if spec is _COLUMN and "personal" in node and VALUE_FIELDS.keys() & node.keys():
            raise ValueError(f"{where} looks personal and holds a value")
        if node.get("values") is False and any(
                VALUE_FIELDS.keys() & c.keys() for c in _columns(node)):
            raise ValueError(f"{where} holds values, but values are off")
    elif isinstance(spec, _Map):
        if not isinstance(node, dict):
            raise ValueError(f"{where} isn't a mapping")
        for key, value in node.items():
            _check(key, _Name, names, where)
            _check(value, spec.of, names, f"{where}.*")
    elif isinstance(spec, list):
        if not isinstance(node, list):
            raise ValueError(f"{where} isn't a list")
        for value in node:
            _check(value, spec[0], names, f"{where}[]")
    elif spec is _Name:
        if not isinstance(node, str) or (names is not None and node not in names):
            raise ValueError(f"{where} holds text that isn't a name from the "
                             "database's catalog")
    elif not spec(node):
        raise ValueError(f"{where} holds something the facts store doesn't allow")


def _entries(doc: dict) -> list[dict]:
    """The tables in a facts file or a piece of a build."""
    return [*(doc.get("tables") or {}).values(),
            *([doc["table"]] if isinstance(doc.get("table"), dict) else [])]


def _columns(doc: dict) -> list[dict]:
    """Every measured column in a facts file or a piece of a build."""
    return [c for t in _entries(doc)
            for c in ((t.get("measured") or {}).get("columns") or {}).values()]


def strip_ranges(doc: dict) -> int:
    """Remove the smallest and largest that `keeps_range` refuses, in
    place: an earlier version kept them for numbers too. How many columns."""
    found = 0
    for table in _entries(doc):
        types = table["declared"]["columns"]
        for name, col in ((table.get("measured") or {}).get("columns") or {}).items():
            if {"min", "max"} & col.keys() and not keeps_range(
                    (types.get(name) or {}).get("type")):
                col.pop("min", None)
                col.pop("max", None)
                found += 1
    return found


def strip_values(doc: dict) -> bool:
    """Remove every value from a facts file or a piece of a build, in
    place, and mark it as holding none. True when there was one."""
    found = False
    for col in _columns(doc):
        for field in VALUE_FIELDS:
            found = col.pop(field, None) is not None or found
    doc["values"] = False
    return found


def values_kept(tables: Iterable[dict]) -> dict:
    """Counts of columns, for what a command says about the values it
    stored: with their list of values, with their first and last date, and
    left out by reason."""
    out = {"lists": 0, "dates": 0, "personal": 0, "marked": 0, "long_text": 0}
    for col in _columns({"tables": dict(enumerate(tables))}):
        why = col.get("personal")
        if why is None:
            out["lists"] += "values" in col
            out["dates"] += "min" in col or "max" in col
        else:
            out["marked" if why == MARKED else "long_text" if why == LONG_TEXT
                else "personal"] += 1
    return out


def stored_text(kept: dict) -> str:
    """`values_kept` in words: what the file has; "" when it has none."""
    return ", and ".join([
        *([f"the list of values of {_plural(kept['lists'], 'column')} (at most "
           f"{MAX_VALUES} different)"] if kept["lists"] else []),
        *([f"the first and last date of {_plural(kept['dates'], 'column')}"]
          if kept["dates"] else [])])


def kept_out_text(kept: dict) -> str:
    """`values_kept` in words: the columns left out; "" when none was."""
    parts = [f"{n:,} {words}" for n, words in (
        (kept["personal"], "may be personal"), (kept["marked"], "marked pii in a contract"),
        (kept["long_text"], "long text")) if n]
    total = kept["personal"] + kept["marked"] + kept["long_text"]
    return f"no value of {_plural(total, 'other column')}: {', '.join(parts)}" \
        if parts else ""


def to_keep_none() -> str:
    return ("to keep none: --no-values for this database, or facts_values: false "
            f"in {settings.user_config_label()} for all")


def missing(doc: dict) -> dict:
    """What a build didn't measure: tables by reason, and how many smaller
    things (a column, a list of values, a link, a count). The one place it
    is worked out, for the file, `init --measure` and `facts status`."""
    tables: dict[str, int] = {}
    other = sum(m.get("count", 1) for m in doc.get("not_checked") or [])
    for table in (doc.get("tables") or {}).values():
        if "not_measured" in table:
            why = table["not_measured"]["reason"]
            tables[why] = tables.get(why, 0) + 1
    for thing in [*_columns(doc), *(doc.get("links") or []),
                  *(doc.get("near_copies") or [])]:
        # A declared link to a table nobody asked for: the table says it.
        other += thing.get("not_measured", {}).get("reason", NOT_ASKED) != NOT_ASKED
    return {"tables": dict(sorted(tables.items())), "other": other}


NEAR_COPY, CUT_DOWN = "near-copy", "most of its columns are in"


def copies(doc: dict) -> str:
    """How many pairs of tables are near-copies, or cut down."""
    cut = sum(c.get("kind") == CUT_DOWN for c in doc["near_copies"])
    return _plural(len(doc["near_copies"]) - cut, "near-copy pair") + (
        f", {_plural(cut, 'pair')} where most of the smaller table's columns "
        "are in the larger one" if cut else "")


def limited(doc: dict) -> bool:
    """Whether a limit stopped the build: the next run goes on from there.
    `doc` is a facts file or a piece of a build."""
    things = [*(doc.get("tables") or {}).values(), *_columns(doc),
              *(doc.get("links") or []), *(doc.get("near_copies") or [])]
    return any(why.get("reason") in LIMITS for why in (
        *(doc.get("not_checked") or []),
        *(t["not_measured"] for t in things if "not_measured" in t)))


def pairs_left(doc: dict) -> int:
    """Pairs of columns that could be links, left when a limit came."""
    return sum(m.get("count", 1) for m in _cut_links(doc))


def _cut_links(doc: dict) -> list[dict]:
    return [m for m in doc.get("not_checked") or []
            if m["what"] == "links" and m["reason"] in LIMITS]


def _limits(doc: dict) -> str:
    reached = {m["reason"] for m in _cut_links(doc)}
    return " and ".join(LIMITS[r] for r in LIMITS if r in reached)


def links_left(doc: dict) -> str:
    """In words, when a limit stopped the search for links; else ""."""
    n = pairs_left(doc)
    if not n:
        return ""
    return (f"not all looked for: {_limits(doc)} with {_plural(n, 'pair')} of "
            "columns still to compare, so a link that isn't listed may exist")


def left_out(doc: dict) -> int:
    """Pairs a build doesn't look at by choice, however often it runs."""
    return sum(m.get("count", 1) for m in doc.get("not_checked") or []
               if m["reason"] == "too many")


def left_out_text(doc: dict) -> str:
    n = left_out(doc)
    return (f"{_plural(n, 'pair')} of columns or tables by choice: only the "
            "likeliest few of each are looked at. Running again won't "
            "change that") if n else ""


def missing_text(doc: dict) -> tuple[str, int]:
    """(`missing` in words, or "", and how many of them were asked for),
    without what is left out by choice."""
    found, pairs = missing(doc), pairs_left(doc)
    found["other"] -= left_out(doc)
    parts = [f"{_plural(n, 'table')} ({LIMITS.get(why, why)})"
             for why, n in found["tables"].items()]
    if pairs:
        parts.append(f"{_plural(pairs, 'pair')} of columns not compared ({_limits(doc)})")
    if found["other"] - pairs:
        parts.append(f"{_plural(found['other'] - pairs, 'smaller thing')} "
                     "(listed in the file)")
    return ", ".join(parts), found["other"] + sum(
        n for why, n in found["tables"].items() if why != NOT_ASKED)


# -- which columns a contract marks --------------------------------------------------

EVERY_TABLE = "*"     # a mark in a contract that doesn't say which table


def marked_columns(marks: dict, relation: str) -> set[str]:
    """The columns (lower case) `marks` has for a table, however it is
    spelled there: `main.people`, `people`. A name that could also be
    another table's counts: more private, never less."""
    names = {EVERY_TABLE, relation.lower()} | contract_v2.dataset_names(
        {"table": relation})
    return {str(c) for n in names for c in marks.get(n) or ()}


def is_marked(column: str, marked: set[str]) -> bool:
    """Marks are written without the spaces around a name."""
    return column.lower() in marked or column.strip().lower() in marked


def _hide_marked(tables: dict, marks: dict) -> bool:
    """Remove the values of marked columns from {relation: its entry}. And
    of the columns the database computes there: from which others isn't
    known."""
    found = False
    for relation, entry in tables.items():
        marked = marked_columns(marks, relation)
        declared = entry["declared"]["columns"]
        near = any(is_marked(n, marked) for n in declared)
        for name, col in ((entry.get("measured") or {}).get("columns") or {}).items():
            mine = is_marked(name, marked)
            if mine or near and declared.get(name, {}).get("generated"):
                col.setdefault("personal", MARKED if mine else COMPUTED)
                for field in VALUE_FIELDS:
                    found = col.pop(field, None) is not None or found
    return found


# -- which database ---------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """The database a connection points at. `id` names its store's folder;
    `connection_id` is the same for every schema of the connection. `root`
    is the project asking: its facts are never stored inside it."""
    kind: str
    id: str
    connection_id: str
    database: str
    root: str | None = None


def _hash(parts: list) -> str:
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:32]


def _as_on_disk(path: str) -> str:
    """The path as its folders spell it: where the disk ignores case,
    `Shop.db` and `shop.db` are one file."""
    head, tail = os.path.split(path)
    if not tail:
        return path
    head = _as_on_disk(head)

    def fold(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()
    try:
        names = os.listdir(head)
        if tail not in names:
            tail = next((n for n in sorted(names) if fold(n) == fold(tail)
                         and os.path.samefile(os.path.join(head, n), path)), tail)
    except OSError:
        pass
    return os.path.join(head, tail)


def require_supported(connections: dict, name: str) -> str:
    """The connection's kind, or why it can't be measured."""
    spec = (connections or {}).get(name)
    if not isinstance(spec, dict):
        from truequery import adapters
        raise FactsError(f"connection {name}: {adapters.no_such_connection(connections)}")
    kind = spec["kind"]
    if kind not in ("sqlite", "mysql"):
        shown = {"postgres": "Postgres", "duckdb": "DuckDB"}.get(kind, kind)
        raise NotSupported(f"connection {name}: measuring isn't supported on "
                           f"{shown} yet (SQLite and MySQL are)")
    return kind


def resolve(root: str, name: str, connections: dict,
            schema: str | None = None, *, any_schema: bool = False,
            must_exist: bool = True) -> Target:
    """The database connection `name` points at, without connecting.
    `any_schema`: the caller only needs `connection_id`. `must_exist=False`:
    only its facts matter, so a SQLite file may be gone."""
    from truequery import adapters
    kind = require_supported(connections, name)
    spec = connections[name]
    try:
        if kind == "sqlite":
            path = adapters.resolve_local_path(root, spec["path"])
            if must_exist and not os.path.isfile(path):
                raise FactsError(f"connection {name}: the database file isn't "
                                 "there")
            what, database = ["sqlite", os.path.normcase(_as_on_disk(path))], "main"
        else:
            from truequery.adapters.mysql import dsn_for
            # Only these four fields: never the password, not even hashed.
            params = dsn_for(spec)
            server = (["socket", params["unix_socket"]] if params.get("unix_socket")
                      else [params["host"].lower(), params["port"]])
            database = params.get("database") or ""
            what = ["mysql", *server, params["user"], database]
    except adapters.AdapterError as exc:
        raise FactsError(f"connection {name}: {exc}") from None
    if kind == "sqlite" and schema and schema.lower() != "main":
        raise FactsError(f"connection {name}: a SQLite file has one schema, main")
    if not schema and not database and not any_schema:
        raise FactsError(f"connection {name}: the connection string names no "
                         "database, so add one to it or pass --schema")
    conn_id = _hash(what)
    if kind == "sqlite" or not schema or schema == database:
        return Target(kind, conn_id, conn_id, database, root)
    return Target(kind, _hash(what + ["schema", schema]), conn_id, schema, root)


# -- the store ----------------------------------------------------------------------

def _base() -> str:
    base = settings.cache_base()
    if base is None:
        raise FactsError("there's no home folder to keep facts in: set HOME, "
                         "or XDG_CACHE_HOME to an absolute path")
    return base


def _root() -> str:
    return os.path.join(_base(), "truequery", "facts")


def require_outside(root: str) -> None:
    """Refuse a facts folder inside the project `root`, links followed:
    what is in a project gets committed, copied and shared."""
    folder, root = os.path.realpath(_root()), os.path.realpath(root)
    at, above = folder, os.path.dirname(folder)
    while at != root and not _same_folder(at, root):
        if at == above:
            return
        at, above = above, os.path.dirname(above)
    raise FactsError(
        f"facts can hold values from your data, so they can't be kept inside "
        f"the project, and {shown(folder)} is in it. "
        + ("XDG_CACHE_HOME says so: set it to a folder outside the project"
           if os.path.isabs(os.environ.get("XDG_CACHE_HOME") or "") else
           "That is your home folder's cache: set XDG_CACHE_HOME to a full "
           "path outside the project")
        + ". Nothing was stored")


def _same_folder(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


@contextlib.contextmanager
def _plain_errors():
    try:
        yield
    except safewrite.UnsafePathError as exc:
        raise FactsError(f"the facts folder {_root()} can't be used: {exc}") from None
    except OSError as exc:
        raise FactsError(f"the facts folder {_root()} can't be used: "
                         f"{exc.strerror or type(exc).__name__}") from None


class Store:
    """One database's folder. Only the files named at the top of this
    module are ever written or removed, never through a link, and nothing
    is written inside the project `root`."""

    def __init__(self, store_id: str, root: str | None = None) -> None:
        if not _ID.fullmatch(store_id):
            raise ValueError("not a store id")
        self.base, self.root = _base(), root
        self.folder = os.path.join(_root(), store_id)
        self._lock = None

    def path(self, name: str) -> str:
        return os.path.join(self.folder, name)

    def _make_folder(self) -> None:
        if self.root is not None:
            require_outside(self.root)
        os.makedirs(self.base, exist_ok=True)
        safewrite.makedirs(self.base, self.folder, perm=0o700)
        if os.name != "nt":
            for folder in (os.path.dirname(self.folder), self.folder):
                os.chmod(folder, 0o700)   # also one that was already there

    def _read_text(self, name: str) -> str | None:
        """The file's text; None when it isn't there or isn't text."""
        with _plain_errors():
            path = safewrite.check(self.base, self.path(name))
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                             | getattr(os, "O_NONBLOCK", 0)
                             | getattr(os, "O_BINARY", 0))
            except FileNotFoundError:
                return None
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return None
                return handle.read().decode("utf-8", "replace")

    def _read_json(self, name: str) -> dict:
        try:
            data = json.loads(self._read_text(name) or "")
        except (ValueError, RecursionError):
            return {}
        return data if isinstance(data, dict) and data.get("version") == VERSION \
            else {}

    def _write(self, name: str, text: str | Iterable[str]) -> None:
        with _plain_errors():
            self._make_folder()
            safewrite.replace_text(self.base, self.path(name), text,
                                   newline="\n", perm=0o600)

    # store.json: names only (the database, marked columns), no values.
    def meta(self) -> dict:
        return self._read_json(STORE)

    def meta_lost(self) -> bool:
        """Something is stored, but store.json is gone, damaged or another
        version's: the choice about values can't be read."""
        return not self.meta() and bool(set(self.files()[0]) - {LOCK})

    def set_meta(self, **changes) -> dict:
        meta = {**self.meta(), "version": VERSION, **changes}
        self._write(STORE, json.dumps(meta, indent=1, sort_keys=True) + "\n")
        return meta

    # facts.json
    def facts(self) -> dict:
        """The finished facts; {} when there are none, or another version
        of TrueQuery wrote them. Without a value in the file that may not
        be there: every one while the person's config turns values off."""
        return _obey([self.facts_as_stored()])[0]

    def facts_as_stored(self) -> dict:
        """Only to count or remove values: never to show one."""
        doc = self._read_json(FACTS)
        try:
            check(doc, None)
        except ValueError:
            return {}
        return doc

    def write_facts(self, doc: dict, names: set[str] | None) -> None:
        """Never with a value that may not be there: they can have been
        turned off since the build began."""
        _obey([doc])
        check(doc, names)
        doc["missing"] = missing(doc)
        # ASCII only: a value with control characters or half a character
        # is escaped, and the file prints safely.
        # Written piece by piece: it can be tens of megabytes.
        self._write(FACTS, itertools.chain(json.JSONEncoder(
            indent=1, allow_nan=False).iterencode(doc), "\n"))

    def facts_text(self) -> str | None:
        """facts.json as it is on disk, to tell one file from another."""
        return self._read_text(FACTS)

    # map.json: what `facts map` worked out from facts.json, names and
    # counts only; worked out again when the facts or TrueQuery change.
    def map_text(self) -> str | None:
        return self._read_text(MAP)

    def write_map(self, text: str) -> None:
        """Kept only beside the facts it was worked out from: not when they
        were forgotten meanwhile (the folder would hold nothing but this)."""
        if self._read_text(FACTS) is not None:
            self._write(MAP, text)

    # progress.jsonl
    def pieces(self) -> list[dict]:
        """The finished pieces of a build that was stopped, as `facts`. A
        last line cut short by the stop is dropped."""
        return _obey(self.pieces_as_stored())

    def pieces_as_stored(self) -> list[dict]:
        out = []
        for line in (self._read_text(PROGRESS) or "").split("\n"):
            try:
                piece = json.loads(line)
                check_piece(piece, None)
            except (ValueError, RecursionError):
                continue
            out.append(piece)
        return out

    def write_pieces(self, pieces: list[dict]) -> None:
        _obey(pieces)
        self._write(PROGRESS, (_line(p) for p in pieces))

    def add_piece(self, piece: dict, names: set[str]) -> None:
        _obey([piece])
        check_piece(piece, names)
        with _plain_errors():
            self._make_folder()
            with safewrite.open_text(self.base, self.path(PROGRESS), "a",
                                     newline="\n", perm=0o600) as handle:
                handle.write(_line(piece))

    def remove(self, *names: str) -> int:
        """Remove files of ours by name; the count removed. A link goes,
        never what it points at."""
        removed = 0
        with _plain_errors():
            safewrite.check(self.base, self.folder)
            for name in names:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.path(name))
                    removed += 1
        return removed

    def files(self) -> tuple[list[str], list[str]]:
        """(ours, anything else) in the folder."""
        with _plain_errors():
            safewrite.check(self.base, self.folder)
            try:
                found = sorted(os.listdir(self.folder))
            except FileNotFoundError:
                return [], []
        ours = [n for n in found if _OURS.fullmatch(n)]
        return ours, [n for n in found if n not in ours]

    def remove_leftovers(self) -> None:
        """Temp files of a run that was killed while writing: they can hold
        values. Call with the lock held."""
        self.remove(*[n for n in self.files()[0] if n.endswith(".tmp")])

    def size(self) -> int:
        total = 0
        for name in self.files()[0]:
            with contextlib.suppress(OSError):
                total += os.lstat(self.path(name)).st_size
        return total

    def drop_values(self) -> bool:
        """Remove every stored value now. True when there was one. Call with
        the lock held."""
        self.remove_leftovers()
        doc, found = self.facts_as_stored(), False
        if doc:
            found = strip_values(doc)
            self.write_facts(doc, None)
        else:
            self.remove(FACTS)   # unreadable: it could hold anything
        pieces = self.pieces_as_stored()
        for piece in pieces:
            found = strip_values(piece) or found
        if self._read_text(PROGRESS) is not None:
            self.write_pieces(pieces)
        return found

    def drop_ranges(self) -> bool:
        """Remove now what `keeps_range` refuses. True when there was any.
        Call with the lock held."""
        self.remove_leftovers()
        doc, pieces = self.facts_as_stored(), self.pieces_as_stored()
        if not doc:
            self.remove(FACTS)   # unreadable: it could hold anything
        in_facts, in_pieces = strip_ranges(doc), sum(map(strip_ranges, pieces))
        if in_facts:
            self.write_facts(doc, None)
        if in_pieces:
            self.write_pieces(pieces)
        return bool(in_facts or in_pieces)

    def mark(self, private: dict) -> dict[str, list[str]]:
        """Add {table: columns} a contract marks `pii: true` to the marks
        kept here, remove what is stored of their values now, and return
        them all. A mark stays until `forget`: another project on this
        database, whose contracts don't have it, must not bring the values
        back. Call with the lock held."""
        before = self.meta().get("marked")
        marks = {str(t).lower(): set(map(str, cols)) for t, cols in (
            before.items() if isinstance(before, dict) else ())
            if isinstance(cols, list)}
        for table, cols in private.items():
            marks.setdefault(table.lower(), set()).update(c.lower() for c in cols)
        doc, pieces = self.facts_as_stored(), self.pieces_as_stored()
        for tables in [doc.get("tables") or {}, *(
                {p["name"]: p["table"]} for p in pieces if "table" in p)]:
            for relation, entry in tables.items():   # store.json was lost
                for name, col in ((entry.get("measured") or {}).get("columns")
                                  or {}).items():
                    if col.get("personal") == MARKED:
                        marks.setdefault(relation.lower(), set()).add(name.lower())
        kept = {t: sorted(c) for t, c in sorted(marks.items()) if c}
        self.set_meta(marked=kept)
        if not doc:
            self.remove(FACTS)       # unreadable: it could hold anything
        elif _hide_marked(doc["tables"], kept):
            self.write_facts(doc, None)
        for p in pieces:
            if "table" in p:
                _hide_marked({p["name"]: p["table"]}, kept)
        if self._read_text(PROGRESS) is not None:
            self.write_pieces(pieces)
        return kept

    def locked(self) -> bool:
        try:
            with self.lock():
                return False
        except FactsError:
            return True

    @contextlib.contextmanager
    def lock(self):
        """One build (or forget) at a time per database. The operating
        system drops the lock when the process ends, however it ends."""
        with _plain_errors():
            self._make_folder()
            path = self.path(LOCK)
            handle = safewrite.open_text(self.base, path, "a", perm=0o600)
        try:
            if not _try_lock(handle, path):
                raise FactsError("another truequery is measuring this database "
                                 "now. Wait for it, or stop it, then try again")
            yield
        finally:
            handle.close()


def _try_lock(handle, path: str) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    # Removed by a `forget` between our open and our lock: not the same
    # file any more, so it guards nothing.
    try:
        return os.path.samestat(os.fstat(handle.fileno()), os.lstat(path))
    except OSError:
        return False


def _obey(docs: list[dict]) -> list[dict]:
    """The facts files or pieces, in place, without the values that may not
    be there."""
    off = any(docs) and settings.facts_values_off()
    for doc in filter(None, docs):
        (strip_values if off else strip_ranges)(doc)
    return docs


def _line(piece: dict) -> str:
    return json.dumps(piece, allow_nan=False) + "\n"


def stores() -> list[Store]:
    """Every store in the cache, by folder name."""
    with _plain_errors():
        base, root = _base(), _root()
        safewrite.check(base, root)
        try:
            found = sorted(os.listdir(root))
        except FileNotFoundError:
            return []
    return [Store(n) for n in found if _ID.fullmatch(n)]


def stores_for(target: Target) -> list[Store]:
    """The connection's stores: its own database, then any other schema
    measured through it."""
    out = []
    for store in stores():
        if os.path.basename(store.folder) == target.id:
            out.insert(0, store)
        elif store.meta().get("connection_id") == target.connection_id:
            out.append(store)
    return out


def forget(store: Store) -> dict:
    """Remove what the store wrote. {"files", "bytes", "left"}: `left` is
    how many files in its folder aren't ours (they stay, and so does the
    folder)."""
    with store.lock():
        size = store.size()
        ours, other = store.files()
        removed = store.remove(*[n for n in ours if n != LOCK])
        if os.name != "nt":
            store.remove(LOCK)
    if os.name == "nt":   # an open file can't be removed there
        store.remove(LOCK)
    with contextlib.suppress(OSError):
        os.rmdir(store.folder)
        os.rmdir(os.path.dirname(store.folder))
    return {"files": removed, "bytes": size, "left": len(other)}


def refuse_values() -> None:
    """`--values` can't turn on what the person's config turned off."""
    off = settings.facts_values_off()
    if off:
        raise FactsError(f"--values can't be used: {off}. Nothing was changed")


def remove_values(target: Target) -> str:
    """What the rules don't allow any more goes first, as for `--no-values`.
    What the person's config turned off isn't remembered for the database:
    taking the line out of the config is enough to have values again. In
    words, what was removed, or ""."""
    store = Store(target.id, target.root)
    if not store.files()[0]:
        return ""
    with store.lock():
        if settings.facts_values_off():
            return REMOVED if store.drop_values() else ""
        return REMOVED_RANGES if store.drop_ranges() else ""


REMOVED = "removed the values stored before"
REMOVED_RANGES = ("removed the smallest and largest of number columns, stored by an "
                  "earlier version")


def turn_values_off(target: Target) -> bool:
    """`--no-values`: remove what is stored and remember the choice, before
    anything else can fail. True when there was a value."""
    store = Store(target.id, target.root)
    with store.lock():
        found = store.drop_values()
        store.set_meta(kind=target.kind, database=target.database, values=False,
                       connection_id=target.connection_id)
    return found


def choose_values(meta: dict, flag: bool | None, lost: bool = False
                  ) -> tuple[bool, str | None]:
    """(store values?, a line to say) from the flag and the choice the
    store remembers. `lost`: it can't be read, so it could have been no."""
    if flag is None:
        if lost:
            return False, ("no values stored: the record of your choice about "
                           "them can't be read, and it may have been "
                           "--no-values (--values turns them on)")
        if meta.get("values") is False:
            return False, ("no values stored: they were turned off for this "
                           "database before (--values turns them on)")
        return True, None
    return flag, None


# -- `truequery facts status` and `facts forget` --------------------------------------

def _size(n: int) -> str:
    return f"{n / 1_048_576:,.1f} MB" if n >= 1_048_576 else f"{n / 1024:,.1f} KB"


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def shown(name: str) -> str:
    """A database's own name for something, safe to print on one line."""
    return "".join(c if c.isprintable() else "?" for c in str(name))


def _old_ranges(columns: int) -> str:
    return (f"the smallest and largest of {_plural(columns, 'number column')}, "
            "stored by an earlier version")


def status_lines(name: str, store: Store) -> list[str]:
    """What is stored for one database. No values, and no table names."""
    meta, doc, why_off = store.meta(), store.facts_as_stored(), settings.facts_values_off()
    head = f"connection {name}, {meta.get('kind', '?')} database " \
           f"{shown(meta.get('database', '?'))}"
    ours, _other = store.files()
    off = why_off or ("--no-values" if meta.get("values") is False else "")
    if not {FACTS, PROGRESS} & set(ours):
        return [f"connection {shown(name)}: nothing measured yet (truequery init "
                f"--from-db {SA.arg(name) or '<connection>'} --measure)"
                + (f". No values will be stored ({off})" if off else "")]
    lines, unread = [head], FACTS in ours and not doc
    if doc:
        done = [t for t in doc["tables"].values() if "measured" in t]
        lines.append(f"  facts     {_plural(len(done), 'table')} measured, "
                     f"{_plural(len(doc['links']), 'link')}, "
                     f"{copies(doc)}")
        if links_left(doc):
            lines.append(f"  links     {links_left(doc)}")
        left, asked = missing_text(doc)
        if left:
            lines.append(f"  missing   {left}")
        if left_out(doc):
            lines.append(f"  left out  {left_out_text(doc)}")
        at = sorted(t["measured"]["at"] for t in done)
        if at:
            lines.append(f"  from      {at[0]}" + (
                f" to {at[-1]}" if at[-1] != at[0] else "")
                + " (rows added since aren't in them)")
    if unread:
        lines.append("  facts     not readable by this version of TrueQuery; "
                     "measure again")
    pieces = store.pieces_as_stored()
    # What is kept for the run after a limit isn't a build that was stopped.
    if PROGRESS in ours and not (pieces and limited(doc) and all(
            p["digest"] == doc.get("links_digest") for p in pieces)):
        n = sum(1 for p in pieces if p["piece"] == "table")
        of = f" of {meta['tables']:,}" if isinstance(meta.get("tables"), int) else ""
        lines.append(f"  build     not finished: {n:,}{of} tables done "
                     + ("(running now)" if store.locked() else
                        "(run the same command to go on)"))
    elif doc:
        lines.append("  build     finished" + (
            f", with {_plural(asked, 'thing')} not measured" if asked else "")
            + (f" ({ADDED_NOTHING if meta.get('stuck') else GO_ON})"
               if limited(doc) else ""))
    tables = {**(doc.get("tables") or {}), **{
        p["name"]: p["table"] for p in pieces if "table" in p}}
    older, kept = strip_ranges({"tables": tables}), values_kept(tables.values())
    has, out = stored_text(kept), kept_out_text(kept)
    if unread:
        lines.append("  values    unknown: the facts can't be read"
                     + (f". They aren't shown ({off})" if why_off else ""))
    elif why_off and (has or older):
        lines.append(f"  values    not shown ({off}). Still in the file: "
                     f"{has or _old_ranges(older)}. The next --measure removes them first")
    else:
        lines.append(f"  values    stored: {has}" + (f"; {out}" if out else "")
                     if has else "  values    none stored" + (f" ({off})" if off else ""))
        if has:
            lines.append(f"            {to_keep_none()}")
        if older:
            lines.append(f"            not shown: {_old_ranges(older)}. The next --measure "
                         "removes them first")
    lines.append(f"  size      {_size(store.size())}")
    lines.append(f"  where     {store.path(FACTS if FACTS in ours else PROGRESS)}")
    return lines


def run_status(root: str, connections: dict, only: str | None) -> tuple[int, list, list]:
    """(exit code, stdout lines, stderr lines). Connects to nothing."""
    out, err, mine, code = [], [], set(), 0
    for name in ([only] if only else sorted(connections)):
        try:
            target = resolve(root, name, connections, any_schema=True,
                             must_exist=False)
        except NotSupported as exc:
            out.append(str(exc))
            continue
        except FactsError as exc:
            err.append(f"truequery: {exc}")
            code = 2 if only else code
            continue
        found = stores_for(target)
        mine.update(s.folder for s in found)
        if not found:
            out.append(f"connection {shown(name)}: nothing measured yet "
                       f"(truequery init --from-db "
                       f"{SA.arg(name) or '<connection>'} --measure)")
        for store in found:
            out += status_lines(name, store)
    if not only:
        if not connections:
            out.append("no connections in DATA.md here")
        rest = [s for s in stores() if s.folder not in mine]
        if rest:
            out.append(f"{_plural(len(rest), 'other database')} measured on this "
                       f"machine, {_size(sum(s.size() for s in rest))} (not from "
                       "a connection this project can open)")
    return code, out, err


def run_forget(root: str, connections: dict, only: str | None
               ) -> tuple[int, list, list]:
    """Remove one connection's facts, or everyone's (`only=None`)."""
    if only:
        try:
            targets = stores_for(resolve(root, only, connections,
                                         any_schema=True, must_exist=False))
        except NotSupported as exc:
            return 0, [f"{exc}: nothing to remove"], []
        except FactsError as exc:
            return 2, [], [f"truequery: {exc}", "truequery: facts forget --all "
                           "removes every database's facts"]
    else:
        targets = stores()
    out, err = [], []
    for store in targets:
        database = shown(store.meta().get("database", "?"))
        head = f"connection {only}, " if only else ""
        try:
            gone = forget(store)
        except FactsError as exc:
            err.append(f"truequery: {head}database {database}: {exc}")
            continue
        out.append(f"removed {head}database {database}: "
                   f"{_plural(gone['files'], 'file')}, {_size(gone['bytes'])} "
                   f"({store.folder}), and its choice about values"
                   + (f". {_plural(gone['left'], 'file')} TrueQuery didn't write "
                      "stayed" if gone["left"] else ""))
    if not targets:
        out.append("nothing to remove: no facts are stored"
                   + (f" for connection {only}" if only else ""))
    return (2 if err else 0), out, err
