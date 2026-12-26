"""Result checks for `truequery verify --query` (0.3).

The query runs read-only through an adapter; then six checks look at what
came back: `result/join-fanout`, `result/duplicate-output-grain`,
`result/empty-result`, `result/all-null-column`, and (answercheck.py)
`result/value-not-in-column` and `result/null-input-column`. Each yields one
`ResultFinding` per run (fan-out: one per measured table) with a status of
fail, pass, not_applicable or not_verified, and every status reaches the
receipt.

No value from the data is ever kept: evidence, session.json, the receipt
and `--json` hold only counts, column and table names, and the checks' own
numbers. The one exception is the result table (`render_result_table`),
which `verify --query` prints to stdout only (and into `--json` only with
`--rows`), at most RESULT_ROWS rows, with `pii` columns shown as <pii>.

The adapters package is imported inside the functions that run queries, so
the hooks can import this module's constants and stay offline
(`tests/test_offline_guards.py`).
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import sqlglot
from sqlglot import exp

from truequery import piimask
from truequery.piimask import EVERY_NAME

FANOUT = "result/join-fanout"
GRAIN = "result/duplicate-output-grain"
EMPTY = "result/empty-result"
ALL_NULL = "result/all-null-column"
VALUE = "result/value-not-in-column"     # answercheck.py
NULL_INPUT = "result/null-input-column"  # answercheck.py
RULES = (FANOUT, GRAIN, EMPTY, ALL_NULL, VALUE, NULL_INPUT)
METRIC = "result/metric-reconciles"     # --metric, or a column named after one (resultmetric.py)
COUNT_STAR = "sql/count-star-after-left-join"   # static; see check_count_star
RECONCILE = "result/row-reconciliation"  # verify --reconcile, or reconciles_with (reconcile.py)
OVERRIDABLE = RULES + (METRIC, RECONCILE)
RETRY_CAP = 3
IDLE_RESET_MINUTES = 30   # a target's retry count starts again after this idle
DEFAULT_MAX_ROWS = 10_000
DEFAULT_TIMEOUT_MS = 15_000
# DATA.md is committed: a cloned repo must not hold a database's session
# open for hours. Five minutes per query at most.
MAX_TIMEOUT_MS = 300_000
CAP_MESSAGE = ("retry cap reached ({cap}/{cap}): stop fixing and report the "
               "open findings in the receipt")
RESULT_ROWS = 20          # rows of the result shown to the agent
CELL_WIDTH = 80           # longer cell text is cut with "…"
PII_MASK = "<pii>"
CATALOG_TABLES = 50       # tables listed by `truequery context`
JINJA_MESSAGE = ("the file has Jinja templates; run `dbt compile` and pass "
                 "the file under `target/compiled/`")


@dataclass(frozen=True)
class ResultFinding:
    rule: str
    severity: str                       # "warning" (every check, for now)
    status: str                         # fail | pass | not_applicable | not_verified
    target: str
    connection: str
    why: str                            # plain English, no data values
    fix: str
    metrics: dict[str, Any] = field(default_factory=dict)
    # Lines with values from the data, for stdout only (never evidence,
    # session, receipt, or --json without --rows).
    display: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class QueryCheckReport:
    target: str
    connection: str
    dialect: str
    sql_sha256: str
    attempt: int
    retry_cap: int
    cap_reached: bool
    static_findings: list[dict]
    result_checks: list[ResultFinding]
    row_count: int | None
    bytes_scanned: int | None
    duration_ms: int | None
    evidence_record: dict[str, Any]

    def to_dict(self) -> dict:
        out = asdict(self)
        for check in out["result_checks"]:
            check.pop("display", None)
        return out


def sql_sha256(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def has_jinja(text: str) -> bool:
    return "{{" in text or "{%" in text


def caps_from_config(cfg: dict | None) -> tuple[int, int]:
    """`verify_query: {max_rows: …, timeout_ms: …}` in DATA.md's tq-config;
    defaults 10,000 rows and 15,000 ms. Raises ValueError on a bad value."""
    block = (cfg or {}).get("verify_query") or {}
    if not isinstance(block, dict):
        raise ValueError("verify_query in DATA.md must be a mapping "
                         "(max_rows, timeout_ms)")
    unknown = sorted(str(k) for k in block if k not in ("max_rows", "timeout_ms"))
    if unknown:
        raise ValueError(f"verify_query in DATA.md has unknown keys: "
                         f"{', '.join(unknown)} (it takes max_rows, timeout_ms)")
    out = []
    for key, default in (("max_rows", DEFAULT_MAX_ROWS),
                         ("timeout_ms", DEFAULT_TIMEOUT_MS)):
        value = block.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"verify_query.{key} in DATA.md must be a "
                             "positive whole number")
        if key == "timeout_ms" and value > MAX_TIMEOUT_MS:
            raise ValueError(f"verify_query.timeout_ms in DATA.md is at most "
                             f"{MAX_TIMEOUT_MS} (5 minutes)")
        out.append(value)
    return out[0], out[1]


# -- the query's shape ---------------------------------------------------------
@dataclass
class Shape:
    select: exp.Select | None = None
    unsupported: str | None = None      # why the fan-out rewrite can't run
    aggregate: bool = False             # an aggregate in the SELECT list
    grouped: bool = False
    tables: list[str] = field(default_factory=list)   # base tables read
    table_sql: dict = field(default_factory=dict)     # label -> its SQL name
    sources: dict = field(default_factory=dict)       # alias -> (name|None, node)
    has_join: bool = False
    # The fan-out check also runs on CTEs, derived tables and set-operation
    # branches (`fanout_scopes`): each is a Shape with a label ("the CTE
    # `st`"; "" for the main query) and the outer CTEs it reads, carried
    # into its counting query.
    label: str = ""
    ctes: list = field(default_factory=list)
    tree: exp.Expression | None = None
    cte_names: set = field(default_factory=set)
    named_main: bool = False   # other SELECTs are measured too: say "main"


def _arg(node, name):
    """sqlglot 30 names some args with a trailing underscore (`from_`)."""
    value = node.args.get(name)
    return value if value is not None else node.args.get(name + "_")


# Spread: repeated rows weight STDDEV and VARIANCE as they weight AVG.
_SPREAD = (exp.Stddev, exp.StddevSamp, exp.StddevPop, exp.Variance,
           exp.VariancePop)
_SPREAD_NAMES = {"Stddev": "STDDEV", "StddevSamp": "STDDEV_SAMP",
                 "StddevPop": "STDDEV_POP", "Variance": "VARIANCE",
                 "VariancePop": "VAR_POP"}
# Spellings sqlglot leaves as unknown functions (it reads STDEV as STDDEV),
# only in the dialect that has them built in: elsewhere the name may be a
# user's own scalar function.
_SPREAD_FNS = {"mysql": frozenset({"std"}),
               "tsql": frozenset({"stdevp", "var", "varp"})}
_AGGS = (exp.Sum, exp.Avg, exp.Count, exp.Min, exp.Max) + _SPREAD
_MEASURES = (exp.Sum, exp.Avg, exp.Count) + _SPREAD


def _mark_spread(tree, dialect) -> None:
    names = _SPREAD_FNS.get((dialect or "").lower(), frozenset())
    if not names:
        return
    for node in tree.find_all(exp.Anonymous):
        if str(node.this).lower() in names and len(node.expressions) == 1:
            node.meta["spread"] = True


def _spread_fn(node) -> bool:
    """MySQL's STD(x), T-SQL's STDEV(x), VAR(x), … (marked at parse)."""
    return isinstance(node, exp.Anonymous) and bool(node.meta.get("spread"))


def _has_agg(node) -> bool:
    return node.find(*_AGGS) is not None or any(
        _spread_fn(n) for n in node.find_all(exp.Anonymous))


def _agg_name(agg) -> str:
    """The function as the finding names it: SUM, AVG, STDDEV_SAMP, …"""
    if isinstance(agg, exp.Anonymous):
        return str(agg.this).upper()
    return _SPREAD_NAMES.get(type(agg).__name__, type(agg).__name__.upper())


def _measure_arg(agg):
    return agg.expressions[0] if isinstance(agg, exp.Anonymous) else agg.this


def table_label(node) -> str:
    """A table as the query names it: `orders`, or `shop.orders`."""
    db = node.args.get("db")
    return f"{db.name}.{node.name}" if db is not None and db.name else node.name


def relation_sql(node, dialect: str) -> str:
    """The table's name only (catalog, schema, table; no alias), quoted as
    the query quoted it, for our own queries and `to_regclass`."""
    parts = {k: node.args[k].copy() for k in ("db", "catalog")
             if node.args.get(k) is not None}
    return exp.Table(this=node.this.copy(), **parts).sql(dialect=dialect)


def parse_shape(sql: str, dialect: str) -> Shape:
    shape = Shape()
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001 - an unreadable query: no shape
        shape.unsupported = "the query couldn't be parsed for the counting query"
        return shape
    while isinstance(tree, exp.Subquery):
        tree = tree.this
    shape.tree = tree
    _mark_spread(tree, dialect)
    cte_names = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    shape.cte_names = cte_names
    for t in tree.find_all(exp.Table):
        if t.name and t.name.lower() not in cte_names:
            shape.table_sql[table_label(t)] = relation_sql(t, dialect)
    shape.tables = sorted(shape.table_sql)
    if isinstance(tree, exp.SetOperation):
        shape.unsupported = "it uses set operations (UNION, INTERSECT, EXCEPT)"
        return shape
    if not isinstance(tree, exp.Select):
        shape.unsupported = "it isn't a plain SELECT"
        return shape
    _fill(shape, tree, cte_names)
    with_ = _arg(tree, "with")
    if with_ is not None and with_.args.get("recursive"):
        shape.unsupported = "it has a recursive CTE"
    elif any(p.find(exp.Subquery, exp.Select) for p in tree.expressions):
        shape.unsupported = "it has a subquery in the SELECT list"
    return shape


def _fill(shape: Shape, select: exp.Select, cte_names: set) -> None:
    """The SELECT's own facts: aggregates, GROUP BY, joins, FROM items."""
    shape.select = select
    projections = select.expressions
    shape.aggregate = any(_has_agg(p) for p in projections)
    shape.grouped = select.args.get("group") is not None
    shape.has_join = bool(select.args.get("joins"))
    from_ = _arg(select, "from")
    nodes = ([from_.this] if from_ is not None else []) + [
        j.this for j in select.args.get("joins") or []]
    for node in nodes:
        alias = node.alias_or_name
        if isinstance(node, exp.Table) and node.name.lower() not in cte_names:
            shape.sources[alias.lower()] = (table_label(node), node)
        else:
            shape.sources[alias.lower()] = (None, node)


# -- CTEs, derived tables and set-operation branches ------------------------------
MAX_SCOPES = 4   # SELECTs the fan-out check measures per query
_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth",
             "seventh", "eighth", "ninth", "tenth")


def _within(inner: str, outer: str) -> str:
    return f"{inner} in {outer}" if outer else inner


def _ctes_of(node) -> tuple[list, bool]:
    with_ = _arg(node, "with")
    if with_ is None:
        return [], False
    return list(with_.expressions), bool(with_.args.get("recursive"))


def _branches(node) -> tuple[list, list]:
    """The branches of a chain of UNION / INTERSECT / EXCEPT, in source
    order, and the operators that join them. A parenthesised set
    operation is one branch (its own branches are named inside it)."""
    branches, ops = [], []
    # Iterative: a chain of thousands of branches mustn't hit the
    # recursion limit. Items are nodes to open, or an operator word.
    todo: list = [node]
    while todo:
        item = todo.pop()
        if isinstance(item, str):
            ops.append(item)
        elif (isinstance(item, exp.SetOperation) and item is not node
              and _arg(item, "with") is None) or (
                item is node and isinstance(item, exp.SetOperation)):
            todo += [item.expression, type(item).__name__.upper(), item.this]
        else:
            branches.append(item)
    return branches, ops


def _walk(node, label: str, visible: list, recursive: bool, out: list,
          top: bool = False, lateral: bool = False) -> None:
    """Every SELECT the fan-out check may measure, in source order, as
    (select, label, the CTEs it can see, whether one of them is recursive,
    top, inside a LATERAL subquery). `visible` is [(name, CTE, recursive)]
    from the enclosing WITH clauses: only the CTEs before it, for a CTE.
    Subqueries in WHERE or the SELECT list aren't scopes."""
    while isinstance(node, exp.Subquery):
        node = node.this
    if not isinstance(node, (exp.Select, exp.SetOperation)):
        return
    ctes, rec = _ctes_of(node)
    if isinstance(node, exp.Select):
        out.append((node, label, list(visible), recursive, top, lateral))
    seen = list(visible)
    for cte in ctes:
        name = cte.alias_or_name
        _walk(cte.this, _within(f"the CTE `{name}`", label), seen,
              recursive or rec, out, lateral=lateral)
        seen.append((name.lower(), cte, rec))
    recursive = recursive or rec
    if isinstance(node, exp.SetOperation):
        branches, ops = _branches(node)
        word = ops[0] if len(set(ops)) == 1 else "set-operation"
        for i, branch in enumerate(branches):
            name = (f"the {_ORDINALS[i]} {word} branch" if i < len(_ORDINALS)
                    else f"{word} branch number {i + 1}")
            _walk(branch, _within(name, label), seen, recursive, out,
                  lateral=lateral)
        return
    from_ = _arg(node, "from")
    items = ([from_.this] if from_ is not None else []) + [
        j.this for j in node.args.get("joins") or []]
    for item in items:
        if isinstance(item, exp.Subquery):
            alias = item.alias_or_name
            name = f"the derived table `{alias}`" if alias else "a derived table"
            _walk(item.this, _within(name, label), seen, recursive, out,
                  lateral=lateral)
        elif isinstance(item, exp.Lateral) and isinstance(
                item.this, (exp.Subquery, exp.Select)):
            # LATERAL and CROSS / OUTER APPLY: named as not checked
            alias = item.alias_or_name or item.this.alias_or_name
            name = (f"the LATERAL subquery `{alias}`" if alias
                    else "a LATERAL subquery")
            _walk(item.this, _within(name, label), seen, recursive, out,
                  lateral=True)


def _is_candidate(select) -> bool:
    return bool(select.args.get("joins")) and any(
        _has_agg(p) for p in select.expressions)


def fanout_scopes(shape: Shape, dialect: str) -> list:
    """The SELECTs with both a join and an aggregate: the main query first,
    then each CTE, derived table (in FROM or JOIN) and set-operation
    branch, in source order. Each is a Shape the fan-out check can run
    on its own."""
    found: list = []
    _walk(shape.tree, "", [], False, found, top=True)
    out = []
    for select, label, visible, recursive, top, lateral in found:
        if not _is_candidate(select):
            continue
        if top:
            out.append(shape)
            continue
        if len(out) >= MAX_SCOPES:
            out.append(Shape(label=label))   # past the limit: only named
            continue
        scope = _scope_shape(select, label, visible, recursive,
                             shape.cte_names)
        if lateral:
            scope.unsupported = LATERAL_WHY
        elif scope.unsupported is None:
            scope.unsupported = _reaches_answer(scope, shape.tree)
        out.append(scope)
    return out


def _scope_shape(select, label, visible, recursive, cte_names) -> Shape:
    """A Shape for a CTE, derived table or set-operation branch. It is
    measured only when its SQL runs on its own: no column of an outer
    query, the outer CTEs it reads carried along, none recursive."""
    shape = Shape(label=label, cte_names=cte_names)
    _fill(shape, select, cte_names)
    own, own_rec = _ctes_of(select)
    needed = _needed_ctes(select, visible)
    names = [n for n, _, _ in visible] + [c.alias_or_name.lower() for c in own]
    outer = _outer_column(select)
    if any(p.find(exp.Subquery, exp.Select) for p in select.expressions):
        shape.unsupported = "it has a subquery in the SELECT list"
    elif outer:
        shape.unsupported = (f"it reads {outer}, a column from outside it, so "
                             "it can't run on its own")
    elif own_rec or recursive or any(rec for _, _, rec in needed):
        shape.unsupported = "it is part of or reads a recursive CTE"
    elif len(names) != len(set(names)):
        shape.unsupported = "a CTE name is defined twice in the query"
    else:
        later = _uncarried_cte(select, needed, cte_names)
        if later and later.lower() in _defined_after(select):
            # SQLite reads a CTE defined later in the same WITH; Postgres
            # and DuckDB read a table of that name: no counting query can
            # be sure to read what the query reads.
            shape.unsupported = (f"it reads {later}, a CTE it can't carry "
                                 "(defined after it), so it can't run on its "
                                 "own")
        elif later:
            shape.unsupported = (f"{later} is also the name of a CTE "
                                 "elsewhere in the query, so it can't run on "
                                 "its own")
    shape.ctes = [cte for _, cte, _ in needed]
    return shape


def _defined_after(select) -> set:
    """Names of the CTEs defined after `select`'s own CTE in its WITH."""
    cte = select.parent
    while isinstance(cte, exp.Subquery):
        cte = cte.parent
    if not isinstance(cte, exp.CTE) or not isinstance(cte.parent, exp.With):
        return set()
    ctes = list(cte.parent.expressions)
    at = next((i for i, c in enumerate(ctes) if c is cte), len(ctes))
    return {c.alias_or_name.lower() for c in ctes[at + 1:]}


def _uncarried_cte(select, needed: list, cte_names: set) -> str | None:
    """A name the scope reads that is a CTE somewhere in the query but
    neither carried nor defined inside the scope itself."""
    inner = {c.alias_or_name.lower() for c in select.find_all(exp.CTE)}
    carried = {n for n, _, _ in needed}
    for node in [select] + [cte.this for _, cte, _ in needed]:
        for t in node.find_all(exp.Table):
            name = t.name.lower()
            if t.args.get("db") is None and name in cte_names \
                    and name not in carried and name not in inner:
                return t.name
    return None


def _needed_ctes(select, visible: list) -> list:
    """The visible CTEs `select` reads, directly or through each other, in
    their order of definition."""
    by_name = {n: (n, cte, rec) for n, cte, rec in visible}
    wanted: set = set()
    todo = [select]
    while todo:
        node = todo.pop()
        for t in node.find_all(exp.Table):
            name = t.name.lower()
            if t.args.get("db") is None and name in by_name \
                    and name not in wanted:
                wanted.add(name)
                todo.append(by_name[name][1].this)
    return [v for v in visible if v[0] in wanted]


def _outer_column(select) -> str | None:
    """A qualified column whose table isn't defined inside `select` (a
    correlated reference), as `alias.column`; None when there is none."""
    defined: set = set()
    for node in select.walk():
        if isinstance(node, (exp.Table, exp.Subquery, exp.Lateral,
                             exp.Unnest, exp.CTE, exp.TableAlias)):
            if node.alias_or_name:
                defined.add(node.alias_or_name.lower())
            if isinstance(node, exp.Table) and node.name:
                defined.add(node.name.lower())
    for col in select.find_all(exp.Column):
        if col.table and col.table.lower() not in defined:
            return f"{col.table}.{col.name}"
    return None


# -- does a scope's total reach the answer? ---------------------------------------
# A CTE, derived table or branch is measured only when one of its measured
# totals reaches the main query's output over all of its rows. Otherwise
# the answer may be right though the scope repeats rows the outer query
# never keeps (`… SELECT s FROM pu WHERE id = 3`), or it may not use the
# total at all: a missed check is better than a false alarm.
NARROWED = "the outer query keeps only some of its rows"
UNUSED = "its total isn't used in the answer"
UNFOLLOWED = "TrueQuery can't follow its total to the answer"
LATERAL_WHY = ("it is a LATERAL subquery, which reads the outer query's rows, "
               "so it can't run on its own")
_REACH_STEPS = 5000   # a bound on the paths followed; past it: UNFOLLOWED


def _reaches_answer(scope: Shape, root) -> str | None:
    """None when a measured total of `scope` reaches the main query's
    output with nothing on the way narrowing its rows: no WHERE, HAVING,
    QUALIFY, LIMIT/TOP/FETCH/OFFSET or DISTINCT ON in an enclosing SELECT,
    each join of it the FROM source or an inner or left join on equalities
    of its group (or partition) columns, no INTERSECT or EXCEPT. Else the
    reason it isn't measured."""
    measures, problem, _ = _all_measures(scope)
    if problem or not measures:
        return None   # _check_scope says why it measures nothing
    select = scope.select
    totals, groups = _scope_columns(select, measures)
    if not totals:
        return UNUSED
    seen: set = set()
    found: set = set()
    memo: dict = {}   # unfiltered answers per CTE and derived table
    work = [(select, frozenset(totals), frozenset(groups))]
    steps = 0
    while work:
        steps += 1
        if steps > _REACH_STEPS:
            found.add(UNFOLLOWED)
            break
        node, t, g = work.pop()
        key = (id(node), t, g)
        if key in seen:
            continue
        seen.add(key)
        if not t:
            found.add(UNUSED)
            continue
        cur = node
        while True:
            parent = cur.parent
            if cur is root or parent is None:
                if _wrapper_limits(root):
                    found.add(NARROWED)
                    break
                return None   # the main query's output
            if isinstance(parent, exp.Subquery) and not isinstance(
                    parent.parent, (exp.From, exp.Join)):
                cur = parent   # parentheses
                continue
            break
        if cur is root or parent is None:
            continue
        if isinstance(parent, exp.CTE):
            own = _out_names(cur)
            carried = _carry(own, parent, t, g)
            if carried is None:
                found.add(UNFOLLOWED)
                continue
            refs = _cte_refs(parent, memo)
            if not refs:
                found.add(UNUSED)
            for ref in refs:
                again = _carry(carried[0], ref, carried[1], carried[2])
                if again is None:
                    found.add(UNFOLLOWED)
                    continue
                _follow(ref, again[1], again[2], work, found, memo)
        elif isinstance(parent, exp.Subquery):   # a derived table
            carried = _carry(_out_names(cur), parent, t, g)
            if carried is None:
                found.add(UNFOLLOWED)
                continue
            _follow(parent, carried[1], carried[2], work, found, memo)
        elif isinstance(parent, exp.SetOperation):
            # the whole chain of set operations above it at once (a long
            # UNION ALL is one deep tree)
            top, narrowed = parent, False
            while True:
                if not isinstance(top, exp.Union) or any(
                        top.args.get(k) for k in ("limit", "offset")):
                    narrowed = True
                    break
                nxt = top.parent
                while isinstance(nxt, exp.Subquery) and not isinstance(
                        nxt.parent, (exp.From, exp.Join)):
                    nxt = nxt.parent
                if not isinstance(nxt, exp.SetOperation):
                    break
                top = nxt
            if narrowed:
                found.add(NARROWED)
                continue
            parent = top
            own, out = _out_names(cur), _out_names(parent)
            if parent.args.get("by_name") or own == out:
                work.append((parent, t, g))
            elif own is None or out is None or len(own) != len(out):
                found.add(UNFOLLOWED)
            else:
                work.append((parent,
                             frozenset(n for n, o in zip(out, own) if o in t),
                             frozenset(n for n, o in zip(out, own) if o in g)))
        else:
            # a subquery in WHERE, ON or HAVING filters; elsewhere (the
            # SELECT list, a LATERAL) its value can't be followed
            filters = parent.find_ancestor(exp.Where, exp.Having, exp.Join)
            found.add(UNUSED if isinstance(parent, (exp.Where, exp.Having))
                      or filters is not None else UNFOLLOWED)
    for reason in (NARROWED, UNFOLLOWED, UNUSED):
        if reason in found:
            return reason
    return UNUSED


def _wrapper_limits(root) -> bool:
    """`(… UNION ALL …) LIMIT 3`: the parentheses around the query hold a
    LIMIT or OFFSET that parse_shape stepped past."""
    node = root.parent
    while isinstance(node, exp.Subquery):
        if any(node.args.get(k) for k in ("limit", "offset")):
            return True
        node = node.parent
    return False


def _scope_columns(select, measures) -> tuple[set, set]:
    """(names of the output columns holding a measured total, names of
    those holding its group or partition columns)."""
    projections = select.expressions
    totals: set = set()
    for _, agg, _ in measures:
        node = agg
        while node.parent is not None and node.parent is not select:
            node = node.parent
        if node in projections:
            totals.add(node.alias_or_name.lower())
    windows = [w for _, _, w in measures if w is not None]
    if select.args.get("group") is not None:
        exprs, _ = _group_exprs(select)
    elif windows:
        common = None
        for w in windows:
            texts = {e.sql() for e in w}
            common = texts if common is None else common & texts
        exprs = [e for e in windows[0] if e.sql() in (common or set())]
    else:
        exprs = []
    texts = {e.sql() for e in exprs or []}
    groups = {p.alias_or_name.lower() for p in projections
              if not _has_agg(p) and not p.find(exp.Window)
              and (p.this if isinstance(p, exp.Alias) else p).sql() in texts}
    return totals, groups


def _out_names(node) -> list | None:
    """The output column names of a SELECT or set operation (its first
    branch's), lowercased; None behind a `*`."""
    while isinstance(node, (exp.Subquery, exp.SetOperation)):
        node = node.this
    if not isinstance(node, exp.Select) or any(
            p.is_star for p in node.expressions):
        return None
    return [p.alias_or_name.lower() for p in node.expressions]


def _carry(names, holder, totals, groups):
    """(names, totals, groups) as `holder` (a CTE, a derived table or a
    table reference) shows them: renamed by position by a column list on
    its alias (`AS s(a, b)`); None when names behind a `*` are renamed."""
    alias = holder.args.get("alias")
    columns = alias.args.get("columns") if alias is not None else None
    if not columns:
        return names, set(totals), set(groups)
    if names is None or len(columns) > len(names):
        return None
    new = [c.name.lower() for c in columns] + names[len(columns):]
    return (new, {n for n, o in zip(new, names) if o in totals},
            {n for n, o in zip(new, names) if o in groups})


def _cte_refs(cte, memo: dict | None = None) -> list:
    """The table references that read `cte`: in the query its WITH belongs
    to, outside the CTE's own body. The references by name are gathered
    once per query (`memo`)."""
    with_ = cte.parent
    owner = with_.parent if with_ is not None else None
    if owner is None:
        return []
    memo = {} if memo is None else memo
    by_name = memo.get(("refs", id(owner)))
    if by_name is None:
        by_name = {}
        for t in owner.find_all(exp.Table):
            if t.args.get("db") is None and t.name:
                by_name.setdefault(t.name.lower(), []).append(t)
        memo[("refs", id(owner))] = by_name
    return [t for t in by_name.get(cte.alias_or_name.lower(), [])
            if t.find_ancestor(exp.CTE) is not cte]


def _follow(ref, totals: set, groups: set, work: list, found: set,
            memo: dict | None = None) -> None:
    """One reference to a scope (a table name or a derived table) in a
    FROM or JOIN: what its SELECT reads of it, and whether it narrows."""
    holder = ref.parent
    if not isinstance(holder, (exp.From, exp.Join)) or not isinstance(
            holder.parent, exp.Select):
        found.add(UNUSED if ref.find_ancestor(exp.Where, exp.Having)
                  else UNFOLLOWED)
        return
    select = holder.parent
    alias = (ref.alias_or_name or "").lower()
    out_totals, out_groups = set(), set()
    for p in select.expressions:
        if isinstance(p, exp.Star) or (isinstance(p, exp.Column)
                                       and isinstance(p.this, exp.Star)
                                       and p.table.lower() == alias):
            out_totals |= totals
            out_groups |= groups
            continue
        name = p.alias_or_name.lower()
        for col in p.find_all(exp.Column):
            if col.name.lower() in totals and (
                    not col.table or col.table.lower() == alias):
                out_totals.add(name)
                break
        bare = p.this if isinstance(p, exp.Alias) else p
        if isinstance(bare, exp.Column) and bare.name.lower() in groups and (
                not bare.table or bare.table.lower() == alias):
            out_groups.add(name)
    if not out_totals:
        found.add(UNUSED)
        return
    if _narrows(select, ref, holder, alias, groups, totals, out_totals,
                {} if memo is None else memo):
        found.add(NARROWED)
        return
    work.append((select, frozenset(out_totals), frozenset(out_groups)))


def _narrows(select, ref, holder, alias: str, groups: set, totals: set,
             out_totals: set, memo: dict) -> bool:
    """`select` keeps only some of the scope's rows. A condition or an
    ordering on its totals alone doesn't count: every group's total
    decides the answer then."""
    # An output alias of a total counts in a WHERE, HAVING or QUALIFY only
    # when no FROM item has a column of that name: databases that accept
    # the alias there read the column first (`SELECT pu.s AS id FROM pu
    # WHERE id = 3` filters on pu.id). ORDER BY reads the alias first.
    shown = _visible_columns(ref, holder, memo) \
        if not select.args.get("joins") else None
    safe_aliases = {n for n in out_totals
                    if shown is not None and n not in shown}

    def on_totals(node, aliases) -> bool:
        cols = list(node.find_all(exp.Column))
        return bool(cols) and not node.find(exp.Select) and all(
            (c.table.lower() == alias and c.name.lower() in totals)
            or (not c.table and (c.name.lower() in totals
                                 or c.name.lower() in aliases))
            for c in cols)
    for key in ("where", "having", "qualify"):
        cond = select.args.get(key)
        if cond is not None and not on_totals(cond, safe_aliases):
            return True
    if select.args.get("limit") is not None \
            or select.args.get("offset") is not None:
        order = select.args.get("order")
        if order is None or not all(on_totals(o, out_totals)
                                    for o in order.expressions):
            return True
    distinct = select.args.get("distinct")
    if distinct is not None and distinct.args.get("on") is not None:
        return True
    joins = select.args.get("joins") or []
    from_ = _arg(select, "from")
    before = [from_.this] if from_ is not None and from_.this is not None \
        else []
    present = holder is not None and not isinstance(holder, exp.Join)
    for join in joins:
        side = (join.args.get("side") or "").upper()
        kind = (join.args.get("kind") or "").upper()
        method = (join.args.get("method") or "").upper()
        on, using = join.args.get("on"), join.args.get("using")
        if method == "NATURAL" or kind in ("SEMI", "ANTI"):
            return True
        if on is not None and _on_filters(on, alias, groups):
            return True
        cross = (on is None and not using) or kind == "CROSS"
        if join is holder:
            if cross:
                return True   # the scope joined by a comma or CROSS JOIN
            if using:
                if not all(u.name.lower() in groups for u in using):
                    return True
            elif not _on_groups(on, alias, groups):
                return True
            # kept whole only as the preserved side, or beside sides that
            # keep every group
            if side not in ("RIGHT", "FULL") and not all(
                    _unfiltered(i, memo) for i in before):
                return True
            present = True
        elif present and not cross and side not in ("LEFT", "FULL") \
                and not _unfiltered(join.this, memo):
            return True   # an inner or right join to a filtered side
        before.append(join.this)
    return False


def _visible_columns(ref, holder, memo: dict) -> set | None:
    """The column names a scope reference shows in its SELECT (renamed by
    a column list on its alias), or None when unknown (a `*`)."""
    if not isinstance(holder, exp.From):
        return None
    if isinstance(ref, exp.Subquery):
        body = ref.this
    else:
        cte = _cte_for(ref, memo) if isinstance(ref, exp.Table) else None
        if cte is None:
            return None
        carried = _carry(_out_names(cte.this), cte, set(), set())
        if carried is None or carried[0] is None:
            return None
        body, names = None, carried[0]
    if body is not None:
        names = _out_names(body)
        if names is None:
            return None
    carried = _carry(names, ref, set(), set())
    if carried is None or carried[0] is None:
        return None
    return set(carried[0])


def _on_filters(on, alias: str, groups: set) -> bool:
    """A join condition that picks rows: a comparison with a literal, an
    IN or EXISTS, or a column of the scope that isn't a group column."""
    if on.find(exp.In, exp.Exists, exp.Subquery, exp.Select):
        return True
    for cmp in on.find_all(exp.Binary):
        if isinstance(cmp, (exp.Predicate,)) and not isinstance(
                cmp, (exp.And, exp.Or)) and any(
                isinstance(x, (exp.Literal, exp.Null, exp.Boolean)) or (
                    isinstance(x, exp.Neg) and isinstance(x.this, exp.Literal))
                for x in (cmp.this, cmp.expression)):
            return True
    return any(c.table.lower() == alias and c.name.lower() not in groups
               for c in on.find_all(exp.Column))


_UNFILTERED_DEPTH = 50


def _unfiltered(item, memo: dict, depth: int = 0) -> bool:
    """A FROM item that keeps every row of what it reads: a base table, or
    a CTE or derived table with no WHERE, HAVING, QUALIFY, LIMIT, OFFSET or
    DISTINCT ON, not a total over no groups, whose own inner joins are to
    such sides. VALUES and a SELECT with no FROM pick rows. Each CTE and
    derived table is decided once (`memo`); past _UNFILTERED_DEPTH levels,
    or for a CTE that reads itself, the answer is no."""
    if depth > _UNFILTERED_DEPTH:
        return False
    if isinstance(item, exp.Table) and item.name:
        node = _cte_for(item, memo)
        if node is None:
            return True   # a table
        query = node.this
    elif isinstance(item, exp.Subquery):
        node, query = item, item.this
    else:
        return False
    if id(node) in memo:
        return bool(memo[id(node)])   # None while being decided: no
    memo[id(node)] = None
    memo[id(node)] = _query_unfiltered(query, memo, depth + 1)
    return memo[id(node)]


def _cte_for(table, memo: dict):
    """The CTE a table reference reads (the nearest WITH defining its
    name), or None for a table."""
    if table.args.get("db") is not None:
        return None
    name, node = table.name.lower(), table.parent
    while node is not None:
        with_ = _arg(node, "with")
        if isinstance(with_, exp.With):
            names = memo.get(("with", id(with_)))
            if names is None:
                names = {}
                for cte in with_.expressions:
                    names.setdefault(cte.alias_or_name.lower(), cte)
                memo[("with", id(with_))] = names
            cte = names.get(name)
            if cte is not None and table.find_ancestor(exp.CTE) is not cte:
                return cte
        node = node.parent
    return None


def _query_unfiltered(query, memo: dict, depth: int) -> bool:
    while isinstance(query, exp.Subquery):
        if any(query.args.get(k) for k in ("limit", "offset")):
            return False
        query = query.this
    if isinstance(query, exp.SetOperation):
        if not isinstance(query, exp.Union) or any(
                query.args.get(k) for k in ("limit", "offset")):
            return False
        return _query_unfiltered(query.this, memo, depth + 1) and \
            _query_unfiltered(query.expression, memo, depth + 1)
    if not isinstance(query, exp.Select):
        return False
    if any(query.args.get(k) is not None for k in (
            "where", "having", "qualify", "limit", "offset")):
        return False
    distinct = query.args.get("distinct")
    if distinct is not None and distinct.args.get("on") is not None:
        return False
    if query.args.get("group") is None and any(
            _has_agg(p) and not p.find(exp.Window)
            for p in query.expressions):
        return False   # one total row
    from_ = _arg(query, "from")
    if from_ is None or from_.this is None:
        return False   # SELECT 3 AS id
    if not _unfiltered(from_.this, memo, depth + 1):
        return False
    for join in query.args.get("joins") or []:
        side = (join.args.get("side") or "").upper()
        kind = (join.args.get("kind") or "").upper()
        method = (join.args.get("method") or "").upper()
        on = join.args.get("on")
        if method == "NATURAL" or kind in ("SEMI", "ANTI") \
                or side in ("RIGHT", "FULL"):
            return False
        if on is not None and _on_filters(on, "", set()):
            return False
        if side != "LEFT" and not _unfiltered(join.this, memo, depth + 1):
            return False
    return True


def _on_groups(on, alias: str, groups: set) -> bool:
    """`on` is only equalities, each with a group column of `alias` on one
    side and nothing of it on the other."""
    parts, todo = [], [on]
    while todo:
        node = todo.pop()
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.And):
            todo += [node.this, node.expression]
        else:
            parts.append(node)
    for part in parts:
        if not isinstance(part, exp.EQ):
            return False
        sides = [part.this, part.expression]
        mine = [isinstance(x, exp.Column) and x.table.lower() == alias
                and x.name.lower() in groups for x in sides]
        other = [any(c.table.lower() == alias for c in x.find_all(exp.Column))
                 for x in sides]
        if not ((mine[0] and not other[1]) or (mine[1] and not other[0])):
            return False
    return True


# -- window functions ------------------------------------------------------------
# Ranking and navigation functions (ROW_NUMBER, RANK, LAG, FIRST_VALUE, …)
# add nothing up, so they are never measured. SUM, AVG or COUNT used as a
# window over a whole partition is a measure, like a grouped aggregate.
GROUPED_WINDOW = ("a window aggregate over grouped rows adds up group rows, "
                  "not table rows, so it isn't measured")
RUNNING_WINDOW = ("it has a running or framed window aggregate (ORDER BY or a "
                  "frame in OVER), which isn't measured")
UNKNOWN_WINDOW = ("it has a function TrueQuery doesn't know, which may be an "
                  "aggregate (then windows add up groups, not table rows), so "
                  "its window aggregates aren't measured")
UNNAMED_WINDOW = ("a window it names isn't defined in the query's WINDOW "
                  "clause, so that window aggregate isn't measured")


def _alias_partition(partition, select) -> str | None:
    """A PARTITION BY name that is an alias of the SELECT list (not a
    column of that name): the counting query can't read it."""
    aliases = {p.alias.lower(): p.this for p in select.expressions
               if isinstance(p, exp.Alias)}
    for e in partition:
        if isinstance(e, exp.Column) and not e.table \
                and e.name.lower() in aliases:
            inner = aliases[e.name.lower()]
            if not (isinstance(inner, exp.Column)
                    and inner.name.lower() == e.name.lower()):
                return e.name
    return None


def _window_of(agg):
    """The Window whose function `agg` is (through FILTER, IGNORE NULLS),
    or None. An aggregate inside a window's argument or ORDER BY
    (SUM(SUM(x)) OVER (), RANK() OVER (ORDER BY SUM(x))) is a grouped one."""
    node = agg
    while isinstance(node.parent, (exp.Filter, exp.IgnoreNulls,
                                   exp.RespectNulls)) \
            and node.parent.this is node:
        node = node.parent
    parent = node.parent
    return parent if isinstance(parent, exp.Window) and parent.this is node \
        else None


def _window_spec(win, select):
    """(PARTITION BY expressions, has ORDER BY, has a frame) with a named
    window (`OVER w`, `WINDOW w AS (…)`) resolved; None when a name isn't
    defined."""
    partition = list(win.args.get("partition_by") or [])
    order, frame = win.args.get("order"), win.args.get("spec")
    name, seen = win.args.get("alias"), set()
    while name is not None:
        key = name.name.lower()
        if key in seen:
            return None
        seen.add(key)
        named = next((w for w in select.args.get("windows") or []
                      if isinstance(w.this, exp.Identifier)
                      and w.this.name.lower() == key), None)
        if named is None:
            return None
        partition = partition or list(named.args.get("partition_by") or [])
        order = order or named.args.get("order")
        frame = frame or named.args.get("spec")
        name = named.args.get("alias")
    return partition, order is not None, frame is not None


def _plain_aggregates(select) -> bool:
    """An aggregate that isn't itself a window function: the query is
    grouped (one group without GROUP BY), and windows run on its groups."""
    nodes = list(select.expressions)
    if select.args.get("having") is not None:
        nodes.append(select.args["having"])
    return any(_window_of(agg) is None
               for node in nodes for agg in node.find_all(exp.AggFunc,
                                                          exp.Anonymous)
               if not isinstance(agg, exp.Anonymous) or _spread_fn(agg))


def window_text(partition) -> str:
    """`PARTITION BY m.status`, or `OVER ()`; `PARTITION BY …` when an
    expression is more than a column (it may hold a literal)."""
    if not partition:
        return "OVER ()"
    if all(isinstance(e, exp.Column) for e in partition):
        return "PARTITION BY " + ", ".join(e.sql() for e in partition)
    return "PARTITION BY …"


def _value_columns(node) -> list:
    """The columns whose values an aggregate adds up or counts. A column
    used only to decide (a CASE WHEN or IIF condition, or a comparison
    summed as 0/1, like SUM(p.category = 'toys')) isn't one: in
    COUNT(CASE WHEN p.category = 'toys' THEN 1 END) each row counts once,
    however often a lookup row of p repeats across the join."""
    if node is None or isinstance(node, (exp.Predicate, exp.Connector,
                                         exp.Not)):
        return []
    if isinstance(node, exp.Case):
        out = []
        for branch in node.args.get("ifs") or []:
            out += _value_columns(branch.args.get("true"))
        return out + _value_columns(node.args.get("default"))
    if isinstance(node, exp.If):
        return (_value_columns(node.args.get("true"))
                + _value_columns(node.args.get("false")))
    if isinstance(node, exp.Column):
        return [node]
    out = []
    for child in node.iter_expressions():
        out += _value_columns(child)
    return out


def _measures(shape: Shape):
    """(alias, aggregate) for each grouped SUM/AVG/COUNT(x) in the SELECT
    list, and a reason when one can't be tied to a single table (see
    `_all_measures`; window measures are left out here)."""
    found, problem, _ = _all_measures(shape)
    return [(alias, agg) for alias, agg, window in found
            if window is None], problem


def _all_measures(shape: Shape):
    """(measures, problem, notes). Each measure is (alias, aggregate,
    window): window is None for a grouped SUM/AVG/COUNT(x), or the
    PARTITION BY list of a SUM/AVG/COUNT(x) used as a window over its
    whole partition (no ORDER BY, no frame). DISTINCT aggregates and
    COUNT(*) are left out. `problem` says when one can't be tied to a
    single table. Only the columns an aggregate adds up or counts tie it
    to a table (see _value_columns); one whose value is a constant, like
    COUNT(CASE WHEN … THEN 1 END), counts rows, as COUNT(*) does, and is
    left out too. `notes` are why window aggregates weren't measured:
    after grouping they add up groups, not table rows; a running or
    framed window adds up a different set for each row."""
    out, problem, distinct_only, notes = [], None, False, []
    select = shape.select
    grouped = shape.grouped or _plain_aggregates(select)
    having = select.args.get("having")
    unknown = any(isinstance(n, exp.Anonymous) and not _spread_fn(n)
                  for p in list(select.expressions)
                  + ([having] if having is not None else [])
                  for n in p.walk())
    for proj in select.expressions:
        for agg in proj.find_all(*_MEASURES, exp.Anonymous):
            if isinstance(agg, exp.Anonymous) and not _spread_fn(agg):
                continue
            arg = _measure_arg(agg)
            if isinstance(arg, exp.Distinct):
                distinct_only = True
                continue
            if isinstance(arg, exp.Star) or arg is None:
                continue
            window = None
            win = _window_of(agg)
            if win is not None:
                spec = _window_spec(win, select)
                why = (GROUPED_WINDOW if grouped else UNKNOWN_WINDOW
                       if unknown else UNNAMED_WINDOW
                       if spec is None else RUNNING_WINDOW
                       if spec[1] or spec[2] else None)
                named = None if why or spec is None else _alias_partition(
                    spec[0], select)
                if named:
                    why = (f"its window partitions by {named}, a name from "
                           "its own SELECT list, which the counting query "
                           "can't read, so that window aggregate isn't "
                           "measured")
                if why:
                    if why not in notes:
                        notes.append(why)
                    continue
                window = spec[0]
            aliases = set()
            for col in _value_columns(arg):
                if col.table:
                    aliases.add(col.table.lower())
                elif len(shape.sources) == 1:
                    aliases.add(next(iter(shape.sources)))
                else:
                    spelled = " or ".join(f"{al}.{col.name}"
                                          for al in shape.sources)
                    problem = (f"{col.name} in an aggregate isn't qualified "
                               f"with its table (write {spelled})")
            if len(aliases) > 1:
                problem = "an aggregate's expression spans tables"
            elif aliases:
                out.append((aliases.pop(), agg, window))
    if not out and distinct_only and problem is None:
        problem = ("its only aggregates are DISTINCT ones, which repeated rows "
                   "don't change")
    return out, problem, notes


def _group_exprs(select: exp.Select):
    """The GROUP BY expressions (positions and select aliases resolved;
    GROUP BY ALL as the SELECT list's other columns), or a reason."""
    group = select.args.get("group")
    if group is None:
        return [], None
    projections = select.expressions
    if any(isinstance(g, (exp.Rollup, exp.Cube, exp.GroupingSets))
           for g in group.expressions) or any(
            group.args.get(k) for k in ("grouping_sets", "cube")):
        return None, "GROUP BY ROLLUP, CUBE or GROUPING SETS isn't read yet"
    if group.args.get("all"):
        if any(p.is_star or p.find(exp.Window) for p in projections):
            return None, ("GROUP BY ALL beside a * or a window function "
                          "isn't read yet")
        return [(p.this if isinstance(p, exp.Alias) else p).copy()
                for p in projections if not _has_agg(p)], None
    by_alias = {p.alias.lower(): p.this for p in projections
                if isinstance(p, exp.Alias)}
    out = []
    for g in group.expressions:
        if isinstance(g, exp.Literal) and g.is_int:
            idx = int(g.this) - 1
            if not 0 <= idx < len(projections):
                return None, "a GROUP BY position is outside the SELECT list"
            g = projections[idx]
            g = g.this if isinstance(g, exp.Alias) else g
        elif isinstance(g, exp.Column) and not g.table and \
                g.name.lower() in by_alias:
            g = by_alias[g.name.lower()]
        if _has_agg(g):
            return None, "GROUP BY has an aggregate in it"
        out.append(g.copy())
    return out, None


def fanout_sql(shape: Shape, alias: str, key: tuple[str, ...],
               dialect: str, groups=None) -> str:
    """The counting query: the original's CTEs, FROM, JOINs and WHERE,
    projecting the GROUP BY values (or `groups`: a window's PARTITION BY
    list) and T's key. `joined_rows` counts rows whose key is non-NULL (an
    outer join's NULL-extended rows aren't T's rows); `distinct_keys`
    counts distinct (group, key) pairs among them. joined_rows >
    distinct_keys means a row of T is counted twice in the same group."""
    select = shape.select
    if groups is None:
        groups, _ = _group_exprs(select)
    else:
        groups = [g.copy() for g in groups]
    base = select.copy()
    with_ = _arg(base, "with")
    for arg in ("with", "with_", "group", "having", "order", "limit", "offset",
                "distinct", "qualify", "windows"):
        base.set(arg, None)
    cols = [exp.alias_(g, f"_tq_g{i}") for i, g in enumerate(groups)]
    keys = [f"_tq_k{i}" for i in range(len(key))]
    cols += [exp.alias_(exp.Column(this=exp.to_identifier(k),
                                   table=exp.to_identifier(alias)), name)
             for k, name in zip(key, keys)]
    base.set("expressions", cols)
    ctes = [c.sql(dialect=dialect) for c in shape.ctes]
    ctes += [c.sql(dialect=dialect) for c in (with_.expressions if with_ else [])]
    ctes.append(f"_tq_base AS ({base.sql(dialect=dialect)})")
    not_null = " AND ".join(f"{k} IS NOT NULL" for k in keys)
    every = ", ".join([f"_tq_g{i}" for i in range(len(groups))] + keys)
    return (f"WITH {', '.join(ctes)} SELECT "
            f"(SELECT COUNT(*) FROM _tq_base WHERE {not_null}) AS joined_rows, "
            f"(SELECT COUNT(*) FROM (SELECT DISTINCT {every} FROM _tq_base "
            f"WHERE {not_null}) AS _tq_d) AS distinct_keys")


# -- running the extra queries --------------------------------------------------
MAX_PROBES = 40   # extra queries the result checks may run per verify


class ProbeLog(list):
    """The extra queries' records (purpose, bytes, duration: never a value),
    plus a summary for the run's metrics: how many ran, their total time,
    the budget, and how many were refused by a cap."""

    def __init__(self, records, summary: dict):
        super().__init__(records)
        self.summary = summary


class Runner:
    """Extra queries share the original's caps: the time left from
    timeout_ms, and the row cap. They also share one budget: at most
    `max_probes` extra queries per verify. A query a cap stops is never
    skipped silently: run() returns the reason, and the check reports it
    as not verified."""

    def __init__(self, adapter, dialect: str, max_rows: int, timeout_ms: int,
                 started: float, max_probes: int = MAX_PROBES):
        self.adapter, self.dialect = adapter, dialect
        self.max_rows, self.timeout_ms, self.started = max_rows, timeout_ms, started
        self.max_probes = max_probes
        self.queries: list[dict] = []
        self.attempts = 0
        self.probe_s = 0.0
        self.refused: dict[str, int] = {}
        # A measured key re-confirmed (or not) once per verify, by table.
        self.reconfirmed: dict = {}

    def left_ms(self) -> int:
        return self.timeout_ms - int((time.monotonic() - self.started) * 1000)

    def _refuse(self, kind: str, reason: str):
        self.refused[kind] = self.refused.get(kind, 0) + 1
        return None, reason

    def budget_text(self) -> str:
        n = self.max_probes
        return (f"the result checks' budget of {n} extra "
                f"quer{'y' if n == 1 else 'ies'} per verify was used up")

    def run(self, sql: str, purpose: str):
        """(result, None) or (None, reason): never raises, never a value."""
        from truequery.adapters import errors, sql_gate
        gate = sql_gate.check_readonly(sql, self.dialect)
        if not gate.ok:
            return self._refuse("error", (
                f"the check's own query was refused ({gate.reason})"))
        if self.attempts >= self.max_probes:
            n = self.max_probes
            return self._refuse("budget", (
                f"the result checks' budget of {n} extra "
                f"quer{'y' if n == 1 else 'ies'} per verify was used up "
                "before this check could run"))
        left = self.left_ms()
        if left < 1:
            return self._refuse("time", (
                f"the {self.timeout_ms} ms time cap was used up before this "
                "check could run"))
        self.attempts += 1
        t0 = time.monotonic()
        try:
            res = self.adapter.execute_readonly(sql, max_rows=self.max_rows,
                                                timeout_ms=left)
        except errors.QueryTimeout:
            self.probe_s += time.monotonic() - t0
            return self._refuse("time", (
                f"the check's query ran past the {self.timeout_ms} ms time cap"))
        except errors.AdapterError as exc:
            self.probe_s += time.monotonic() - t0
            return self._refuse("error", f"the check's query failed: {exc}")
        self.probe_s += time.monotonic() - t0
        self.queries.append({"purpose": purpose,
                             "bytes_scanned": res.bytes_scanned,
                             "duration_ms": res.duration_ms})
        return res, None

    def adopt(self, reads) -> None:
        """Count the key lookup's catalog reads (`keylookup.CatalogReads`):
        those already sent, and from now on each as it is sent."""
        if reads is None or reads.runner is self:
            return
        for rec in reads.before:
            self.attempts += 1
            if rec is not None:
                self.queries.append(rec)
                self.probe_s += rec["duration_ms"] / 1000
        reads.before, reads.runner = [], self

    def catalog_read(self, purpose: str, call):
        """One catalog read for a key lookup, counted like an extra query;
        not sent once the budget is used up (raises: the name lends no key)."""
        if self.attempts >= self.max_probes:
            # Said where the key would have been used (review S3).
            self.lookups_refused = getattr(self, "lookups_refused", 0) + 1
            raise RuntimeError("the result checks' query budget is used up")
        self.attempts += 1
        t0 = time.monotonic()
        try:
            result = call()
        finally:
            spent = time.monotonic() - t0
            self.probe_s += spent
        self.queries.append({"purpose": purpose, "bytes_scanned": None,
                             "duration_ms": round(spent * 1000, 1)})
        return result

    def summary(self) -> dict:
        """Counts and milliseconds only. `probes` counts every extra query
        sent to the database, including ones that failed or timed out;
        the `queries` list holds only those that returned. The reads that
        tell which table a name is, for a dbt or measured key, count too
        (`adopt`); the database's own key and column lookups don't."""
        return {"probes": self.attempts,
                "probe_ms": round(self.probe_s * 1000, 1),
                "probe_budget": self.max_probes,
                "refused_budget": self.refused.get("budget", 0),
                "refused_time": self.refused.get("time", 0),
                "failed": self.refused.get("error", 0)}

    def log(self) -> ProbeLog:
        return ProbeLog(self.queries, self.summary())


def stopped(summary: dict | None) -> bool:
    """Whether a cap or a failed query kept a check from finishing."""
    summary = summary or {}
    return bool(summary.get("refused_time") or summary.get("refused_budget")
                or summary.get("failed"))


def _n(value: int) -> str:
    return f"{value:,}"


def _rows(value: int) -> str:
    return f"{_n(value)} row{'' if value == 1 else 's'}"


# -- the checks -----------------------------------------------------------------
class KeyIndex(dict):
    """The keys the result checks may use, by table name (lowercase):
    confirmed contracts' keys as the dict itself, then, after the
    database's own keys, `later`: (source, {name: [key, ...]}) tiers, such
    as the dbt manifest's unique tests. A plain dict works too: contracts
    only."""

    def __init__(self, keys: dict | None = None,
                 later: list | None = None) -> None:
        super().__init__(keys or {})
        self.later: list[tuple[str, dict]] = list(later or [])


# Where a key came from, as `key_source` in a finding's metrics.
CONTRACT, DATABASE, DBT, MEASURED = "contract", "database", "dbt", "measured"


def _key_for(name: str, node, contract_keys: dict, adapter,
             dialect: str) -> tuple[str, ...] | None:
    return key_and_source(name, node, contract_keys, adapter, dialect)[0]


def key_and_source(name: str, node, contract_keys: dict, adapter,
                   dialect: str, prefer=None
                   ) -> tuple[tuple[str, ...] | None, str | None]:
    """(T's key, where it came from), in this order: a confirmed contract's
    `keys:` (`shop.orders`, then the bare `orders`); the catalog's primary
    key, then its unique keys; then the later tiers of a `KeyIndex` (the
    dbt manifest's tests, then the measured facts: a measured key is used
    only once `reconfirm` says it still holds). On Postgres the name
    resolves as Postgres would (`to_regclass`: a bare name through the
    role's `search_path`), so a same-named table in another schema never
    lends its key.

    The first source with a key decides; when it gives the table several
    keys, `prefer` (a function from a key to a rank, lower first) picks
    among them, so the choice never rests on how the keys are named or
    ordered: `pick_key`."""
    bare = name.rpartition(".")[2]
    keys = contract_keys.get(name.lower()) or contract_keys.get(bare.lower())
    if keys:
        return pick_key(keys, prefer), CONTRACT
    found = _catalog_keys(name, node, bare, adapter, dialect)
    if found:
        return pick_key(found, prefer), DATABASE
    for source, tier in getattr(contract_keys, "later", ()):
        # Only the name as the query writes it: the tier was built for this
        # query, each name already resolved on this connection.
        keys = tier.get(name.lower())
        if keys:
            return pick_key(keys, prefer), source
    return None, None


def measured_info(contract_keys, name: str) -> dict:
    """When the key the measured tier gives `name` was measured, and over
    how many rows: {} for any other key."""
    for source, tier in getattr(contract_keys, "later", ()):
        if source == MEASURED:
            return getattr(tier, "info", {}).get(name.lower()) or {}
    return {}


def _day(at: str) -> str:
    return str(at)[:10]


def reconfirm(runner, name: str, node, key, info: dict,
              source: str = MEASURED) -> tuple[dict, str | None]:
    """Check a key on the data as it is now, with one counting query inside
    the result checks' budget: every row has a value in each key column and
    no two rows share one. (metrics, None) when it holds; (metrics, why
    not) when it doesn't, or the query can't run (a cap, an error). Asked
    once per table and key in a verify. A measured key is checked before
    any use; a key a contract or a dbt test declares only before it clears
    a finding (`confirm_clear`). The row count when it was measured is
    shown, never used to decide."""
    cache_key = (name.lower(), tuple(k.lower() for k in key))
    if cache_key in runner.reconfirmed:
        return runner.reconfirmed[cache_key]
    measured = source == MEASURED
    metrics = ({"key_source": MEASURED, "measured_at": _day(info.get("at", "")),
                "measured_rows": info.get("rows")} if measured
               else {"key_source": source})
    now = " now" if measured else ""
    table = node.copy()
    table.set("joins", None)
    table.set("alias", None)
    dialect = runner.dialect
    source = table.sql(dialect=dialect)
    cols = [exp.column(exp.to_identifier(
        k, quoted=not _PLAIN_NAME.fullmatch(k))).sql(dialect=dialect) for k in key]
    filled = " AND ".join(f"{c} IS NOT NULL" for c in cols)
    sql = (f"SELECT (SELECT COUNT(*) FROM {source}) AS table_rows, "
           f"(SELECT COUNT(*) FROM {source} WHERE {filled}) AS filled_rows, "
           f"(SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(cols)} FROM "
           f"{source} WHERE {filled}) AS _tq_k) AS distinct_keys")
    res, reason = runner.run(sql, f"{FANOUT}: re-confirm the "
                                  f"{'measured' if measured else 'declared'} key of {name}")
    if res is None:
        out = ({**metrics, "reconfirmed": False}, reason)
    else:
        rows, filled_n, distinct = (int(v or 0) for v in res.rows[0])
        metrics.update({"rows_now": rows, "reconfirmed": rows == filled_n == distinct})
        if rows == filled_n == distinct:
            out = (metrics, None)
        elif filled_n < rows:
            out = (metrics, f"it has empty cells{now} ({_rows(rows)}, "
                            f"{_n(rows - filled_n)} without a value)")
        else:
            out = (metrics, f"its values repeat{now} ({_rows(rows)}, "
                            f"{_n(distinct)} different values)")
    runner.reconfirmed[cache_key] = out
    return out


def key_note(key, metrics: dict) -> str:
    """Where a key that isn't the database's own came from, for the end of
    a fan-out line: a dbt test, or a measured key with its date, the row
    count then and now; a declared key that cleared a finding says it was
    checked on the data. Nothing for the database's key, nor for a
    contract's on a line that didn't clear (that text is as it always
    was)."""
    source = (metrics or {}).get("key_source")
    keyname = ", ".join(key)
    checked = (f"; re-confirmed on the data now over {_rows(metrics['rows_now'])}"
               if source in (CONTRACT, DBT) and metrics.get("reconfirmed") else "")
    if source == DBT:
        return (f" (key {keyname}: declared by a dbt test, not enforced by "
                f"the database{checked})")
    if source == CONTRACT and checked:
        return f" (key {keyname}: declared in a contract{checked})"
    if source == MEASURED and metrics.get("reconfirmed"):
        return (f" (key {keyname}: measured by truequery init --from-db "
                f"--measure on {metrics['measured_at']} over {_rows(metrics['measured_rows'])}, "
                f"re-confirmed now over {_rows(metrics['rows_now'])})")
    return ""


def unconfirmed(name: str, key, metrics: dict, why: str, connection: str) -> tuple[str, str]:
    """(why, fix) for a measured key that wasn't re-confirmed. When the
    check ran and the key doesn't hold now (its values repeat, or it has
    empty cells), the fix is to tell the user: declaring it would make a
    false key (review S1). When the check couldn't run: measure again."""
    text = (f"the key {name} ({', '.join(key)}) measured on "
            f"{metrics.get('measured_at')} over {_rows(metrics.get('measured_rows') or 0)} "
            f"wasn't re-confirmed, so it isn't used: {why}")
    if "rows_now" in metrics:
        return text, (f"tell the user: {name} has no one row per "
                      f"{', '.join(key)} now, so nothing may rest on it as a key")
    if "budget" in why or "time cap" in why:
        # Measuring again changes nothing a cap stopped (review round 2).
        cap = why.split(" was used up", 1)[0] if " was used up" in why else why
        return text, (f"tell the user the key wasn't re-confirmed: {cap} was "
                      "used up first")
    return text, f"measure again (truequery init --from-db {connection} --measure)"


def declared_unconfirmed(name: str, key, source: str, why: str
                         ) -> tuple[str, str]:
    """(why, fix) for a key a contract or dbt test declares that a verdict
    would clear a finding on, when the data didn't confirm it."""
    where = "a dbt test" if source == DBT else "a contract"
    return (f"the key {name} ({', '.join(key)}) declared by {where} wasn't "
            f"re-confirmed on the data, so it settles nothing: {why}",
            "tell the user the key wasn't checked on the data, so nothing "
            "here rests on it")


def confirm_clear(runner, name: str, node, key, source: str, metrics: dict
                  ) -> tuple[dict, str | None]:
    """Before a verdict clears a finding on a table's key (an average
    within the key, a COUNT(*) over a LEFT JOIN on it, a COUNT that counts
    joined rows): the database's own key needs no check; a measured one
    was re-confirmed already (`usable_key`); a key a contract or dbt test
    declares is checked on the data first, inside the budget. (metrics,
    None) when it may clear; (metrics, why not) when it may not, and then
    the verdict is a not_verified warning, never a pass."""
    if source in (CONTRACT, DBT):
        return reconfirm(runner, name, node, key, {}, source)
    return metrics, None


def clear_refused(finding, name: str, key, metrics: dict, why: str):
    """A finding a declared key would have cleared, after `confirm_clear`
    said no. The key doesn't hold on the data: the finding stays (a
    declared key may raise one), saying so. The check couldn't run: a
    not_verified warning that the key wasn't re-confirmed, never a pass,
    and not a finding either."""
    source = metrics.get("key_source")
    merged = {**finding.metrics, **metrics}
    if "rows_now" in metrics:
        where = "a dbt test" if source == DBT else "a contract"
        return replace(finding, why=f"{finding.why} (the key {', '.join(key)} "
                       f"declared by {where} doesn't hold on the data: {why})",
                       metrics=merged)
    text, fix = declared_unconfirmed(name, key, source, why)
    return replace(finding, status="not_verified", why=text, fix=fix,
                   metrics=merged)


def not_reconfirmed(finding) -> bool:
    """A warning that a key a verdict needed (measured, or declared before
    it clears a finding) wasn't re-confirmed on the data."""
    m = getattr(finding, "metrics", None) or {}
    return (finding.status == "not_verified" and m.get("reconfirmed") is False
            and m.get("key_source") in (MEASURED, CONTRACT, DBT))


def usable_key(name: str, node, contract_keys, runner, prefer=None):
    """(key, source, metrics, why not): the key the checks may rest a
    verdict on (of several, the one `prefer` ranks first). A measured key
    is re-confirmed first; one that isn't comes back with its reason, and
    no verdict may use it."""
    key, source = key_and_source(name, node, contract_keys, runner.adapter,
                                 runner.dialect, prefer)
    if not key:
        return None, None, {}, None
    if source != MEASURED:
        return key, source, {"key_source": source}, None
    metrics, why = reconfirm(runner, name, node, key,
                             measured_info(contract_keys, name))
    return key, source, metrics, why


def pick_key(keys, prefer=None) -> tuple[str, ...]:
    """One of a table's keys: the best ranked by `prefer`, ties (and no
    `prefer`) going to the order the source gives them in (a contract's
    order; the primary key before unique keys)."""
    keys = [tuple(k) for k in keys if k]
    if prefer is None or len(keys) < 2:
        return keys[0]
    return min(keys, key=lambda k: (prefer(k), keys.index(k)))


def key_preference(shape, alias: str, aggs, window=None):
    """How the fan-out check ranks a table's keys for this query: first a
    key that the COUNTs over the table count (`COUNT(o.owner_id)` takes
    `owner_id` over `email`), then one the GROUP BY (or the window's
    PARTITION BY) holds, then the rest. Any of them is a key of the table,
    so the measure is right with each; this picks the one the query's own
    reading (W3-2's count of one picked entity, an average within a key)
    is about."""
    counted: set[str] = set()
    for agg in aggs:
        if isinstance(agg, exp.Count):
            for col in agg.find_all(exp.Column):
                if (col.table and col.table.lower() == alias) or (
                        not col.table and len(shape.sources) == 1):
                    counted.add(col.name.lower())

    def rank(key) -> int:
        cols = {k.lower() for k in key}
        if counted and cols <= counted:
            return 0
        if _groups_hold_key(shape, alias, key, window):
            return 1
        return 2
    return rank


def _catalog_keys(name: str, node, bare: str, adapter,
                  dialect: str) -> list[tuple[str, ...]]:
    """The table's primary key, then its unique keys, as the catalog has
    them ([] when it names none, or can't be read)."""
    relation = None
    try:
        resolve = getattr(adapter, "resolve_relation", None)
        if resolve is not None:
            relation = resolve(relation_sql(node, dialect))
            if relation is None:
                return []
            schema, _, table = relation.rpartition(".")
            metas = adapter.introspect_schema(schema=schema, tables=[table])
        else:
            metas = adapter.introspect_schema(tables=[bare])
    except Exception:  # noqa: BLE001 - no key is "not applicable", never a crash
        return []
    for meta in metas:
        if relation is not None:
            if meta.relation != relation:
                continue
        elif meta.relation.split(".")[-1].lower() != bare.lower():
            continue
        elif "." in name and meta.relation.lower() != name.lower():
            continue
        keys = [tuple(meta.primary_key)] if meta.primary_key else []
        keys += [tuple(k) for k in meta.unique_keys or []
                 if k and tuple(k) not in keys]
        if keys:
            return keys
    return []


def check_fanout(shape, runner, contract_keys, target, connection,
                 cases: list | None = None, deferred: list | None = None
                 ) -> list:
    """One finding per measured table (per window partition, for a window
    measure), for each SELECT measured (`fanout_scopes`). A repeated table
    that is only counted is also added to `cases`: run_checks has
    joinedrows.py settle, last, whether the COUNT means the joined rows.
    With `deferred`, only the main query runs now; the CTEs, derived
    tables and branches are put in `deferred` for `check_deferred`, which
    run_checks calls after the checks on the final result, so they can't
    use up the budget before those run."""
    out: list = []
    tree = shape.tree
    if tree is None or (shape.unsupported and not isinstance(
            tree, exp.SetOperation)
            and shape.unsupported != "it has a subquery in the SELECT list"):
        # unparseable, not a SELECT, or a recursive CTE: nothing to measure
        _check_scope(shape, runner, contract_keys, target, connection, cases,
                     out)
        return out
    try:
        scopes = fanout_scopes(shape, runner.dialect)
    except RecursionError:
        out.append(ResultFinding(
            FANOUT, "warning", "not_applicable", target, connection,
            "the query is nested too deeply to be read for the counting "
            "query", "", {}))
        return out
    if not scopes:
        if isinstance(tree, exp.SetOperation):
            out.append(ResultFinding(
                FANOUT, "warning", "not_applicable", target, connection,
                "no SELECT in it (set-operation branch, CTE or derived table) "
                "has both a join and an aggregate", "", {}))
        else:
            _check_scope(shape, runner, contract_keys, target, connection,
                         cases, out)
        return out
    later = []
    shape.named_main = len(scopes) > 1
    for scope in scopes[:MAX_SCOPES]:
        if scope is shape or deferred is None:
            _check_scope(scope, runner, contract_keys, target, connection,
                         cases, out)
        else:
            later.append(scope)
    rest = [s.label or "the main query" for s in scopes[MAX_SCOPES:]]
    if deferred is not None:
        deferred += later
        deferred.append(rest)
    else:
        _too_many(rest, target, connection, out)
    return out


def check_deferred(deferred: list, runner, contract_keys, target, connection,
                   cases: list | None, out: list) -> None:
    """Run the scopes `check_fanout` put off, adding to `out` (the main
    query's fan-out findings, so the order stays main query first)."""
    for item in deferred:
        if isinstance(item, Shape):
            _check_scope(item, runner, contract_keys, target, connection,
                         cases, out)
        else:
            _too_many(item, target, connection, out)


def _too_many(rest: list, target, connection, out: list) -> None:
    """One line for the scopes past the limit: the first 3 by their own
    name (not the path to them), then how many more; the full list is in
    the metrics."""
    if rest:
        n = len(rest)
        names = [label.split(" in the ")[0] for label in rest[:3]]
        shown = ", ".join(names)
        if n > 3:
            shown += f" and {n - 3} more"
        out.append(ResultFinding(
            FANOUT, "warning", "not_applicable", target, connection,
            f"{n} more scope{'s' if n > 1 else ''} not checked: limit of "
            f"{MAX_SCOPES} ({shown})", "",
            {"scopes_not_checked": rest}))


def _check_scope(shape, runner, contract_keys, target, connection, cases,
                 out: list) -> None:
    """The fan-out check on one SELECT, its findings added to `out`. A
    CTE's, derived table's or branch's findings name it, in their text and
    as `scope` in their metrics."""
    label = shape.label
    shown = label or ("the main query" if shape.named_main else "")
    at = f" in {shown}" if shown else ""
    tag = f" (in {shown})" if shown else ""

    def scoped(metrics: dict) -> dict:
        return {**metrics, "scope": label or "the main query"}

    def na(why, table=None):
        metrics = {"table": table} if table else {}
        out.append(ResultFinding(FANOUT, "warning", "not_applicable", target,
                                 connection, why + tag, "", scoped(metrics)))
    if shape.unsupported:
        return na(shape.unsupported)
    if not shape.has_join:
        return na("the query has no join")
    if not shape.aggregate:
        return na("no aggregate in the SELECT list (row-level duplicates "
                  "are the grain check's job: pass --grain)")
    measures, problem, notes = _all_measures(shape)
    _, gproblem = _group_exprs(shape.select)
    problem = problem or gproblem
    if problem:
        return na(problem)
    if not measures:
        for note in notes:
            na(note)
        return None if notes else na(
            "no SUM, AVG or COUNT over a table's column")
    units: dict = {}
    for alias, agg, window in measures:
        wkey = None if window is None else tuple(
            e.sql(dialect=runner.dialect) for e in window)
        units.setdefault((alias, wkey), (window, []))[1].append(agg)
    flat = [(alias, agg) for alias, agg, _ in measures]
    failed_alias: set = set()
    lookup_refused: set = set()
    keys: dict = {}
    for (alias, wkey), (window, aggs) in units.items():
        name, node = shape.sources.get(alias, (None, None))
        if alias in failed_alias:
            continue
        if name is None:
            failed_alias.add(alias)
            na(f"{alias} is a CTE or subquery, so it has no confirmed key",
               alias)
            continue
        if alias not in keys:
            # Of several keys, the one this query's COUNTs or GROUP BY are
            # about (`key_preference`), never the first by name.
            before = getattr(runner, "lookups_refused", 0)
            keys[alias] = usable_key(
                name, node, contract_keys, runner,
                key_preference(shape, alias,
                               [a for al, a in flat if al == alias], window))
            if not keys[alias][0] and getattr(runner, "lookups_refused", 0) > before:
                lookup_refused.add(alias)
        key, source, kmetrics, unsure = keys[alias]
        if not key:
            failed_alias.add(alias)
            if alias in lookup_refused:
                # The read that tells which table the name is (for a dbt or
                # measured key) wasn't sent: not "no key".
                out.append(ResultFinding(
                    FANOUT, "warning", "not_verified", target, connection,
                    f"no key of {name} was re-confirmed: "
                    f"{runner.budget_text()} before the key could be looked "
                    "up" + tag,
                    "tell the user the double-counting check didn't run on "
                    f"{name}", scoped({"table": name})))
                continue
            na(f"no confirmed key for {name}", name)
            continue
        if unsure:
            # A measured key that doesn't hold now, or couldn't be checked:
            # a warning, never a finding or a pass.
            failed_alias.add(alias)
            why, fix = unconfirmed(name, key, kmetrics, unsure, connection)
            out.append(ResultFinding(FANOUT, "warning", "not_verified", target,
                                     connection, why + tag, fix, scoped({
                                         "table": name, "key": list(key),
                                         **kmetrics})))
            continue
        note = key_note(key, kmetrics)
        wtext = None if window is None else window_text(window)
        written = aggs   # as the query has them, for joinedrows below
        if _groups_hold_key(shape, alias, key, window) and any(
                isinstance(a, exp.Avg) for a in aggs):
            # Each group holds one row of the table: its repeats all carry
            # the same value, so an average of them is that value. Only a
            # key the data holds now proves that: the database's own, a
            # measured one re-confirmed in this verify, or a declared one
            # (a contract's, a dbt test's: not enforced) checked on the
            # data first (`confirm_clear`).
            cmetrics, cwhy = confirm_clear(runner, name, node, key, source,
                                           kmetrics)
            if cwhy and "rows_now" not in cmetrics:
                # The check couldn't run (a limit, an error): a warning,
                # never a pass, and not a finding either.
                why, fix = declared_unconfirmed(name, key, source, cwhy)
                out.append(ResultFinding(
                    FANOUT, "warning", "not_verified", target, connection,
                    why + tag, fix, scoped({"table": name, "key": list(key),
                                            **cmetrics})))
                continue
            if cwhy:
                # The key doesn't hold on the data: measured as before (a
                # declared key may raise a finding), and the line says so.
                where = "a dbt test" if source == DBT else "a contract"
                kmetrics = cmetrics
                if note.endswith(")"):
                    # One bracket, not two in a row (review S8).
                    note = note[:-1] + f"; it doesn't hold on the data: {cwhy})"
                else:
                    note += (f" (the key {', '.join(key)} declared by {where} "
                             f"doesn't hold on the data: {cwhy})")
            else:
                kmetrics = cmetrics
                note = key_note(key, kmetrics)
                aggs = [a for a in aggs if not isinstance(a, exp.Avg)]
            if not aggs:
                group = "group" if window is None else "partition"
                out.append(ResultFinding(
                    FANOUT, "warning", "pass", target, connection,
                    f"no fan-out effect on {name}{at}: each {group} is one "
                    f"{name} row, so AVG over it is that row's value{note}",
                    "", scoped({"table": name, "key": list(key),
                                **kmetrics, "avg_within_key": True,
                                **({"window": wtext} if wtext else {})})))
                continue
        sql = fanout_sql(shape, alias, key, runner.dialect, window)
        res, reason = runner.run(sql, f"{FANOUT} on {name}")
        if res is None:
            out.append(ResultFinding(FANOUT, "warning", "not_verified", target,
                                     connection, reason + tag, "",
                                     scoped({"table": name})))
            continue
        joined, distinct = (int(v or 0) for v in res.rows[0])
        metrics = scoped({"table": name, "key": list(key), **kmetrics,
                          "joined_rows": joined, "distinct_keys": distinct})
        if wtext:
            metrics["window"] = wtext
        if distinct > 0 and joined > distinct:
            per = ((" per group" if shape.grouped else "") if window is None
                   else " per partition" if window else "")
            ratio = joined / distinct
            metrics["rows_per_key"] = round(ratio, 2)
            keyname = ", ".join(key)
            # Only the row ratio is measured: never a size or direction for
            # the value (larger rows may repeat more; AVG can go either way).
            why = (f"{name} rows repeat after the join{at}: {_n(joined)} joined "
                   f"rows for {_n(distinct)} distinct {name} ({keyname}){per}, "
                   f"so they are counted {ratio:.2f} times each on average; "
                   + _agg_effect([(alias, a) for a in aggs], alias, name,
                                 wtext) + note)
            # A COUNT beside an AVG stays a finding (joinedrows settles a
            # COUNT on its own), even when the AVG itself is exact.
            if cases is not None and all(isinstance(a, exp.Count)
                                         for a in written):
                from truequery import joinedrows
                cases.append(joinedrows.Case(len(out), shape, alias, name, node,
                                             key, aggs, joined, distinct,
                                             per=per, partition=window))
            out.append(ResultFinding(FANOUT, "warning", "fail", target,
                                     connection, why,
                                     _fanout_fix(shape, alias, name, key,
                                                 flat, window is not None,
                                                 runner.dialect),
                                     metrics))
        else:
            out.append(ResultFinding(FANOUT, "warning", "pass", target,
                                     connection, f"no fan-out on {name}{at}"
                                     + (f" ({wtext} window)" if wtext else "")
                                     + note, "", metrics))
    for note in notes:
        na(note)
    return None


def _groups_hold_key(shape, alias, key, window) -> bool:
    """The GROUP BY (or the window's PARTITION BY) has every column of the
    table's key, written as its own columns."""
    if window is None:
        group = shape.select.args.get("group")
        if group is None or any(v for k, v in group.args.items()
                                if k != "expressions"):
            return False   # ROLLUP / CUBE add rows over several keys
        exprs, _ = _group_exprs(shape.select)
    else:
        exprs = window
    held = set()
    for e in exprs or []:
        while isinstance(e, exp.Paren):
            e = e.this
        if isinstance(e, exp.Column) and (
                (e.table and e.table.lower() == alias)
                or (not e.table and len(shape.sources) == 1)):
            held.add(e.name.lower())
    return bool(key) and {k.lower() for k in key} <= held


def _agg_effect(measures, alias, name, window: str | None = None) -> str:
    """What repeated rows do to each aggregate kind, as a fact, not a size."""
    kinds = {_agg_name(a) for al, a in measures if al == alias}
    over = f"{name} (a window, {window})" if window else name
    bits = []
    counting = [k for k in ("SUM", "COUNT") if k in kinds]
    if counting:
        verb = "count" if len(counting) > 1 else "counts"
        bits.append(f"{' and '.join(counting)} over {over} {verb} some {name} "
                    "more than once")
    weighted = [k for k in ["AVG"] + sorted(kinds - {"SUM", "COUNT", "AVG"})
                if k in kinds]
    if weighted:
        verb = "are" if len(weighted) > 1 else "is"
        bits.append(f"{' and '.join(weighted)} over {over} {verb} weighted "
                    "toward the repeated rows")
    return "; ".join(bits)


_PLAIN_NAME = re.compile(r"[a-z_][a-z0-9_]*")


def _fanout_fix(shape, alias, name, key, measures, window=False,
                dialect: str | None = None) -> str:
    others = [a for a in shape.sources if a != alias]
    used = set()
    select = shape.select
    for node in list(select.expressions) + ([select.args["group"]]
                                            if select.args.get("group") else []):
        for col in node.find_all(exp.Column):
            if col.table:
                used.add(col.table.lower())
    filtering = [a for a in others if a not in used]
    names = [shape.sources[a][0] or a for a in filtering]
    kinds = {type(a).__name__ for al, a in measures if al == alias}
    # A key column with a space or a capital is quoted as the database
    # needs it (`b."Order ID"`).
    keytext = ", ".join(exp.Column(
        this=exp.to_identifier(k, quoted=not _PLAIN_NAME.fullmatch(k)),
        table=exp.to_identifier(alias)).sql(dialect=dialect) for k in key)
    # Most databases have no COUNT(DISTINCT …) as a window.
    if kinds == {"Count"} and not window:
        return f"count each {name} row once: COUNT(DISTINCT {keytext})"
    if filtering and len(filtering) == len(others):
        return (f"the join only filters {name}: use WHERE EXISTS (SELECT 1 "
                f"FROM {', '.join(names)} …) instead of the join")
    return (f"pre-aggregate the joined table to one row per {name} key "
            f"({keytext}) in a CTE or subquery before the join")


@dataclass
class JoinCount:
    """What the data said about one outer join under a COUNT(*): "pass"
    (each kept row meets at most one row, and many kept rows share one:
    the lookup way), "stands" (the finding stays: `why`), or "unverified"
    (a cap stopped the counting query: `why`)."""
    status: str
    join: str            # LEFT or RIGHT (FULL never gets this far)
    side: str            # the nullable side, as the text names it
    kept: str            # the kept side, as the text names it
    why: str = ""
    metrics: dict = field(default_factory=dict)


def count_star_on_data(sql: str, runner) -> list:
    """For each outer join under a COUNT(*) that the SQL doesn't build to
    match once (`_matches_once_by_construction`), one counting query on
    the data, inside the result checks' budget, with the query's own ON
    as written and its filters on the kept side (owner and lead,
    2026-12-25): the rows of the kept side before the join and after it,
    and whether the kept side's ON values repeat. No key is used: a key,
    from any source, says nothing about an ON that isn't a bare key, nor
    about which way the join goes. [] when nothing needs deciding."""
    from truequery.checks import sql as S
    try:
        tree = sqlglot.parse_one(sql, read=runner.dialect)
    except Exception:  # noqa: BLE001 - unreadable: the static finding stands
        tree = None
    if tree is None:
        return [JoinCount("stands", "LEFT", "the joined table", "the other side",
                          "the query couldn't be read again for the check")]
    out, seen = [], set()
    for count in tree.find_all(exp.Count):
        arg = count.this
        if not (isinstance(arg, exp.Star) or (
                isinstance(arg, exp.Literal) and arg.name == "1")):
            continue
        sel = S._owning_select(count)
        if sel is None or id(sel) in seen or not S._outer_joins(sel):
            continue
        seen.add(id(sel))
        for join, side in S._nullable_sides(sel):
            if side is not None and S._matches_once_by_construction(
                    join, sel, side):
                continue
            out.append(_join_on_data(sel, join, side, runner))
    return out


def _side_name(item) -> str:
    if isinstance(item, exp.Table) and item.name:
        return table_label(item)
    return getattr(item, "alias_or_name", "") or "a subquery"


def _with_clause(sel, dialect: str) -> tuple[str, str | None]:
    """("WITH ... ", None) with every CTE the SELECT can see, outermost
    first, so a CTE on either side runs as the query wrote it; ("", why)
    when that can't be exact (a recursive WITH, a name used twice)."""
    withs, node = [], sel
    while node is not None:
        w = node.args.get("with_") if hasattr(node, "args") else None
        if w is not None:
            withs.append(w)
        node = node.parent
    ctes, names = [], set()
    for w in reversed(withs):
        if w.args.get("recursive"):
            return "", "the query's WITH is recursive, so its rows can't be counted apart"
        for cte in w.expressions:
            name = cte.alias_or_name.lower()
            if name in names:
                return "", (f"two CTEs are called {cte.alias_or_name}, so the "
                            "join's sides can't be run apart as written")
            names.add(name)
            ctes.append(cte.sql(dialect=dialect))
    return ("WITH " + ", ".join(ctes) + " " if ctes else ""), None


def _plain_expr(node) -> bool:
    """No subquery, aggregate or window inside: the expression reads the
    current row only."""
    return not any(isinstance(n, (exp.Subquery, exp.Exists, exp.Select,
                                  exp.AggFunc, exp.Window))
                   for n in node.walk())


def _join_on_data(sel, join, side, runner) -> JoinCount:
    from truequery.checks import sql as S
    dialect = runner.dialect
    kind = S._join_side(join)
    joins = list(sel.args.get("joins") or [])
    from_ = sel.args.get("from_")
    first = from_.this if from_ is not None else None
    side_name = _side_name(side) if side is not None else "the rows to its left"
    if kind == "FULL":
        return JoinCount("stands", kind, side_name, "the other side",
                         "a FULL JOIN keeps the unmatched rows of both sides")
    if side is None or first is None:
        return JoinCount("stands", kind, side_name, "the other side",
                         "the RIGHT JOIN's other side is several tables, so its "
                         "rows can't be counted apart")
    i = next(n for n, j in enumerate(joins) if j is join)
    if kind == "LEFT":
        kept_items = [first] + [j.this for j in joins[:i]]
        before = "FROM " + " ".join([first.sql(dialect=dialect)]
                                    + [j.sql(dialect=dialect) for j in joins[:i]])
        after = before + " " + join.sql(dialect=dialect)
    else:   # RIGHT, the first join: its left item is the nullable side
        kept_items = [join.this]
        before = "FROM " + join.this.sql(dialect=dialect)
        after = "FROM " + first.sql(dialect=dialect) + " " + join.sql(dialect=dialect)
    kept_name = (_side_name(kept_items[0]) if len(kept_items) == 1
                 else "the rows to its left")
    # "customers row(s)", or for several tables "row(s) to its left".
    one, many = ((f"{kept_name} row", f"{kept_name} rows") if len(kept_items) == 1
                 else ("row to its left", "rows to its left"))
    base = JoinCount("stands", kind, side_name, kept_name)
    with_sql, why = _with_clause(sel, dialect)
    if why:
        return replace(base, why=why)
    kept_aliases = {S._alias_key(item) for item in kept_items} - {""}
    side_alias = S._alias_key(side)

    def qualified_in(col, aliases) -> bool:
        table = col.args.get("table")
        return table is not None and S._ident_key(table) in aliases

    on = join.args.get("on")
    outside = [c for c in (on.find_all(exp.Column) if on is not None else [])
               if c.args.get("table") is not None and S._owning_select(c) is sel
               and not qualified_in(c, kept_aliases | {side_alias})]
    if outside:
        # A column of an outer query (a correlated subquery): the join
        # can't be counted apart from it.
        return replace(base, why=(
            f"the ON reads {outside[0].sql(dialect=dialect)}, from outside the "
            "join, so its rows can't be counted apart"))
    # The kept side's half of each top-level equality of the ON (or the
    # USING list): its values tell which way the join goes.
    exprs = []
    if join.args.get("using"):
        for ident in join.args["using"]:
            name = ident.name if hasattr(ident, "name") else ""
            alias = kept_items[0].alias_or_name if len(kept_items) == 1 else ""
            if not name or not alias:
                continue   # several tables on the kept side: whose column?
            exprs.append(exp.column(
                exp.to_identifier(name, quoted=not _PLAIN_NAME.fullmatch(name)),
                table=exp.to_identifier(alias, quoted=not _PLAIN_NAME.fullmatch(alias))
            ).sql(dialect=dialect))
    for conj in S._conjuncts(join.args.get("on")):
        if not isinstance(conj, (exp.EQ, exp.NullSafeEQ)):
            continue
        for a, b in ((conj.left, conj.right), (conj.right, conj.left)):
            a_cols, b_cols = list(a.find_all(exp.Column)), list(b.find_all(exp.Column))
            if a_cols and all(qualified_in(c, {side_alias}) for c in a_cols) \
                    and b_cols and _plain_expr(b) \
                    and all(qualified_in(c, kept_aliases) for c in b_cols):
                # An unqualified name may be either side's column (R2-B1:
                # `r.code = label` is regions' label): never read as kept.
                text = b.sql(dialect=dialect)
                if text not in exprs:
                    exprs.append(text)
    if not exprs:
        return replace(base, why=(
            f"the ON sets no column of {side_name} equal to a value of "
            f"{kept_name}, so which way the join goes can't be told"))
    # The query's filters that read only the kept side count: they keep
    # the same rows before the join and after it.
    filters = []
    where = sel.args.get("where")
    for conj in S._conjuncts(where.this if where is not None else None):
        cols = list(conj.find_all(exp.Column))
        if cols and _plain_expr(conj) and all(qualified_in(c, kept_aliases) for c in cols):
            filters.append(f"({conj.sql(dialect=dialect)})")
    cond = " WHERE " + " AND ".join(filters) if filters else ""
    filled = " AND ".join(filters + [f"({e}) IS NOT NULL" for e in exprs])
    listed = ", ".join(f"{e} AS _tq_k{n}" for n, e in enumerate(exprs))
    query = (f"{with_sql}SELECT (SELECT COUNT(*) {before}{cond}) AS kept_rows, "
             f"(SELECT COUNT(*) {after}{cond}) AS joined_rows, "
             f"(SELECT COUNT(*) {before} WHERE {filled}) AS filled_rows, "
             f"(SELECT COUNT(*) FROM (SELECT DISTINCT {listed} {before} WHERE "
             f"{filled}) AS _tq_d) AS distinct_values")
    capped = (runner.refused.get("budget", 0), runner.refused.get("time", 0))
    res, reason = runner.run(query, f"{COUNT_STAR}: count the rows before and after "
                                    f"the {kind} JOIN of {side_name}")
    if res is None:
        if (runner.refused.get("budget", 0), runner.refused.get("time", 0)) != capped:
            return replace(base, status="unverified", why=reason)
        return replace(base, why=reason)
    kept_rows, joined_rows, filled_n, distinct = (int(v or 0) for v in res.rows[0])
    metrics = {"table": side_name, "kept_rows": kept_rows, "joined_rows": joined_rows,
               "kept_values": filled_n, "distinct_values": distinct}
    base = replace(base, metrics=metrics)
    if joined_rows != kept_rows:
        return replace(base, why=(
            f"on the data, the {kind} JOIN meets more than one {side_name} row "
            f"for some {many}: {_rows(kept_rows)} before the join, "
            f"{_rows(joined_rows)} after it"))
    on = ", ".join(exprs)
    if filled_n == 0:
        return replace(base, why=(
            f"on the data, no {one} has a value in {on}, so which way "
            "the join goes can't be told"))
    if filled_n == 1:
        return replace(base, why=(
            f"on the data, only one {one} has a value in {on}, so "
            "which way the join goes can't be told"))
    if distinct >= filled_n:
        return replace(base, why=(
            f"on the data, each of the {_n(filled_n)} {many} holds a "
            f"different {on}, so the join goes from each {one} to its "
            f"{side_name} rows, and one with none still counts 1"))
    return replace(base, status="pass", why=(
        f"COUNT(*) counts each row once: checked on the data, the {kind} JOIN "
        f"of {side_name} keeps one row per {one} ({_rows(kept_rows)} "
        f"before and after), and many {many} share one {side_name} row"))


def _budget_fix(why: str) -> str:
    """The fix for a check a cap stopped: name the cap, never "measure
    again" (it measures nothing the cap stopped)."""
    if "budget" in why:
        return ("tell the user the COUNT(*) wasn't checked on the data: the "
                "result checks' query budget ran out first; or count the "
                "joined table's key instead of *")
    return ("tell the user the COUNT(*) wasn't checked on the data: the time "
            "cap ran out first; or count the joined table's key instead of *")


def check_count_star(sql: str, runner, contract_keys, target, connection,
                     verdicts=None) -> list:
    """For a query the static `sql/count-star-after-left-join` flags,
    decided on the data (`count_star_on_data`): a pass line per outer
    join when each holds, which replaces the static finding; [] when one
    doesn't (the static finding stands, as on `detect`); when a cap
    stopped a count first, the static finding stands beside a warning that
    says so. `contract_keys` is kept for the callers: no key is used."""
    verdicts = count_star_on_data(sql, runner) if verdicts is None else verdicts
    if not verdicts or any(v.status == "stands" for v in verdicts):
        return []
    stopped_ = [v for v in verdicts if v.status == "unverified"]
    if stopped_:
        v = stopped_[0]
        return [ResultFinding(
            COUNT_STAR, "error", "not_verified", target, connection,
            f"the key of {v.side} wasn't re-confirmed on the data, so the "
            f"COUNT(*) over the {v.join} JOIN of {v.side} settles nothing: {v.why}",
            _budget_fix(v.why),
            {"table": v.side, "reconfirmed": False})]
    return [ResultFinding(COUNT_STAR, "error", "pass", target, connection, v.why, "",
                          {**v.metrics, "replaces_static": True}) for v in verdicts]


def check_declared_count_star(clear: dict, sql: str, runner, target, connection,
                              verdicts=None) -> list:
    """A COUNT(*) over an outer join that only a declared key kept quiet
    offline, decided on the data like `check_count_star` (owner,
    2026-12-24: a declared key clears a finding only after a live check):
    each join holds, a pass line; one doesn't, the static finding, with
    the reason (exit 1); a cap stopped a count, the warning that the key
    wasn't re-confirmed (exit unchanged), never a pass."""
    verdicts = count_star_on_data(sql, runner) if verdicts is None else verdicts
    keyed = (clear.get("keys") or [{}])[0]
    base = {"table": keyed.get("table"), "declared_clear": True,
            "static_line": clear.get("line"),
            "declared_keys": declared_signature(clear)}
    standing = [v for v in verdicts if v.status == "stands"]
    if standing:
        v = standing[0]
        return [ResultFinding(COUNT_STAR, "error", "fail", target, connection,
                              f"{clear['why']} ({v.why})", clear["fix"],
                              {**base, **v.metrics})]
    stopped_ = [v for v in verdicts if v.status == "unverified"]
    if stopped_ or not verdicts:
        v = stopped_[0] if stopped_ else None
        table, key = keyed.get("table") or "", tuple(keyed.get("key") or ())
        text, _ = declared_unconfirmed(table, key, keyed.get("source"),
                                       v.why if v else "no join was left to check")
        return [ResultFinding(COUNT_STAR, "error", "not_verified", target, connection,
                              text, _budget_fix(v.why if v else ""),
                              {**base, "key": list(key), "reconfirmed": False,
                               "key_source": keyed.get("source")})]
    return [ResultFinding(COUNT_STAR, "error", "pass", target, connection, v.why, "",
                          {**base, **v.metrics, "replaces_static": True})
            for v in verdicts]


def declared_signature(clear: dict) -> list:
    """The declared keys a static finding was cleared by (`report`'s)."""
    from truequery import report
    return report.declared_signature(clear)


_CLEARED = {
    "sql/group-by-bare-column": (
        "the bare column is one value per group: the key of {table} ({key}) "
        "is in the GROUP BY"),
}


def check_declared_clears(clears: list, runner, target, connection,
                          contract_keys=None) -> list:
    """With the data at hand, a static finding that only a declared key (a
    contract's, a dbt test's, from schema YAML or the manifest) kept quiet
    is decided by the live check on that key, inside the budget (owner,
    2026-12-24): every key holds, a pass naming it "re-confirmed on the
    data"; one doesn't hold, the static finding, saying so (a fail, so the
    exit code is 1); a check can't run, the warning that the key wasn't
    re-confirmed (exit code unchanged). One line per finding."""
    out = []
    for clear in clears:
        rule = clear["rule"]
        base = {"table": clear["keys"][0]["table"] if clear["keys"] else None,
                "declared_clear": True, "static_line": clear.get("line"),
                "declared_keys": declared_signature(clear)}
        if rule == COUNT_STAR:
            continue   # decided on the data: `check_declared_count_star`
        held, refused = [], None
        for k in clear["keys"]:
            table, key, source = k["table"], tuple(k["key"]), k["source"]
            node = None
            if k.get("node"):
                try:
                    node = sqlglot.parse_one(k["node"], read=runner.dialect,
                                             into=exp.Table)
                except Exception:  # noqa: BLE001 - fall back to the name
                    node = None
            if node is None:
                node = exp.to_table(table, dialect=runner.dialect)
            metrics, why = (reconfirm(runner, table, node, key, {}, source)
                            if key else ({"key_source": source,
                                          "reconfirmed": False},
                                         "no key columns were found"))
            if why:
                refused = (table, key, source, metrics, why)
                break
            held.append((table, key, metrics))
        if refused is None:
            table, key, metrics = held[0]
            text = _CLEARED.get(rule, "the key of {table} ({key}) clears it").format(
                table=table, key=", ".join(key),
                join=clear["keys"][0].get("join") or "LEFT")
            notes = "".join(key_note(k, m) for _, k, m in held)
            out.append(ResultFinding(
                rule, "error", "pass", target, connection, text + notes, "",
                {**base, "key": list(key), **metrics,
                 "replaces_static": True}))
            continue
        table, key, source, metrics, why = refused
        where = "a dbt test" if source == DBT else "a contract"
        if "rows_now" in metrics:
            out.append(ResultFinding(
                rule, "error", "fail", target, connection,
                f"{clear['why']} (the key {table} ({', '.join(key)}) declared "
                f"by {where} doesn't hold on the data: {why})", clear["fix"],
                {**base, "key": list(key), **metrics}))
        else:
            text, fix = declared_unconfirmed(table, key, source, why)
            out.append(ResultFinding(
                rule, "error", "not_verified", target, connection, text, fix,
                {**base, "key": list(key), **metrics}))
    return out


def declared_settled(checks) -> list:
    """The static rules a declared key's check on the data settled in this
    run (a pass from `check_declared_clears` or `check_declared_count_star`),
    each with the declared keys it was cleared by (`report.settled_token`),
    for the session entry: the receipt then doesn't call them "not checked
    against the data" while the file's text and those keys are the same."""
    from truequery import report
    return sorted({report.settled_token(c.rule, (c.metrics or {}).get("declared_keys"))
                   for c in checks if c.status == "pass"
                   and (getattr(c, "metrics", None) or {}).get("declared_clear")})


def check_grain(result, runner, sql, grain, target, connection) -> ResultFinding:
    def finding(status, why, fix="", metrics=None):
        return ResultFinding(GRAIN, "warning", status, target, connection, why,
                             fix, metrics or {})
    if not grain:
        return finding("not_applicable", "no grain was given (pass --grain, "
                       "or --dataset for a contract with confirmed keys)")
    lower = [c.lower() for c in result.columns]
    missing = [g for g in grain if g.lower() not in lower]
    label = f"grain ({', '.join(grain)})"
    if missing:
        return finding("not_verified", f"the result has no column "
                       f"{', '.join(missing)}, so the {label} can't be checked")
    idx = [lower.index(g.lower()) for g in grain]
    # MySQL compares text by the column's collation ('Paid' and 'paid' are
    # one value by default), so text keys are counted by the server there.
    by_server = runner.dialect == "mysql" and any(
        isinstance(row[i], (str, bytes)) for row in result.rows for i in idx)
    if not result.truncated and not by_server:
        counts: dict = {}
        nulls = 0
        for row in result.rows:
            tup = tuple(row[i] for i in idx)
            if any(v is None for v in tup):
                nulls += 1
            counts[tup] = counts.get(tup, 0) + 1
        dups = sum(1 for c in counts.values() if c > 1)
        scope = f"across {_rows(result.row_count)}"
    else:
        cols = ", ".join(exp.to_identifier(g, quoted=True).sql(runner.dialect)
                         for g in grain)
        inner = sql.strip().rstrip(";")
        dup_sql = (f"SELECT COUNT(*) FROM (SELECT {cols} FROM ({inner}) AS _tq_q"
                   f" GROUP BY {cols} HAVING COUNT(*) > 1) AS _tq_dup")
        null_sql = (f"SELECT COUNT(*) FROM ({inner}) AS _tq_q WHERE " + " OR ".join(
            f"{c} IS NULL" for c in cols.split(", ")))
        res, reason = runner.run(dup_sql, GRAIN)
        if res is None:
            return finding("not_verified", reason)
        dups = int(res.rows[0][0] or 0)
        res, reason = runner.run(null_sql, GRAIN)
        if res is None:
            return finding("not_verified", reason)
        nulls = int(res.rows[0][0] or 0)
        scope = "across the whole result"
    metrics = {"grain": list(grain), "duplicate_tuples": dups,
               "null_rows": nulls, "rows": result.row_count,
               "truncated": result.truncated}
    if dups or nulls:
        bits = []
        if dups:
            bits.append(f"{_n(dups)} {label} value"
                        f"{' appears' if dups == 1 else 's appear'} more than once")
        if nulls:
            bits.append(f"{_rows(nulls)} have a NULL in the grain")
        return finding("fail", f"{label} isn't unique {scope}: "
                       + "; ".join(bits),
                       "make one row per grain: GROUP BY the grain columns, or "
                       "pre-aggregate the table that repeats them before the "
                       "join", metrics)
    return finding("pass", f"{label} unique", metrics=metrics)


def _total_looks_empty(shape: Shape, result) -> tuple[bool, bool]:
    """(looks empty, known empty) for a total without GROUP BY: a COUNT in
    the row is 0, or every aggregate in it is NULL. Known empty when a bare
    COUNT(*) says 0, so no counting query is needed."""
    projections = shape.select.expressions if shape.select is not None else []
    if (len(projections) != len(result.columns) or not result.rows
            or any(p.find(exp.Star) and not p.find(exp.Count)
                   for p in projections)):
        return False, False
    row = result.rows[0]
    aggs, zero_count, known = [], False, False
    for i, p in enumerate(projections):
        inner = p.this if isinstance(p, exp.Alias) else p
        if not inner.find(exp.AggFunc):
            continue
        aggs.append(row[i])
        if isinstance(inner, exp.Count) and row[i] == 0:
            zero_count = True
            known = known or isinstance(inner.this, exp.Star)
    if not aggs:
        return False, False
    return zero_count or all(v is None for v in aggs), known


def _covered_rows_sql(shape: Shape, dialect: str) -> str:
    """COUNT(*) over the query's FROM, JOINs and WHERE: the rows a total
    without GROUP BY covers."""
    base = shape.select.copy()
    for arg in ("group", "having", "order", "limit", "offset", "distinct",
                "qualify", "windows"):
        base.set(arg, None)
    base.set("expressions", [exp.Count(this=exp.Star())])
    return base.sql(dialect=dialect)


EMPTY_FIX = ("check each WHERE value and join condition against the data (a "
             "misspelled status, a wrong join key, a column that is never "
             "filled, a time zone); if no rows is the right answer, say so to "
             "the user")
TOTAL_FIX = ("check each WHERE value and join condition against the data; if "
             "zero is the right answer, say so to the user")


def check_empty(result, runner, shape, mode: str, target, connection,
                plan=None, pii=None) -> ResultFinding:
    """`result/empty-result`. `mode` is "check", or why it's skipped
    ("allow_empty", "tests"). On a total without GROUP BY, "empty" means a
    COUNT of 0 or every aggregate NULL, over no rows."""
    def finding(status, why, fix="", metrics=None):
        return ResultFinding(EMPTY, "warning", status, target, connection, why,
                             fix, metrics or {})
    if mode == "allow_empty":
        return finding("not_applicable", "--allow-empty was passed: zero rows "
                       "is an accepted answer for this query")
    if mode == "tests":
        return finding("not_applicable", "the file is under a tests folder, "
                       "where zero rows is a passing assertion; pass "
                       "--expect-rows to check it")
    total = (shape.aggregate and not shape.grouped and shape.select is not None
             and result.row_count == 1)
    if total:
        looks, known = _total_looks_empty(shape, result)
        if not looks:
            return finding("pass", "the total covers rows",
                           metrics={"rows": result.row_count})
        if not known:
            res, reason = runner.run(_covered_rows_sql(shape, runner.dialect),
                                     f"{EMPTY} (rows the total covers)")
            if res is None:
                return finding("not_verified", reason)
            covered = int(res.rows[0][0] or 0)
            if covered:
                return finding("pass", f"the total covers {_rows(covered)}",
                               metrics={"rows": 1, "covered_rows": covered})
    elif result.row_count > 0:
        return finding("pass", "rows returned",
                       metrics={"rows": result.row_count})
    with_rows = []
    for table in shape.tables:
        ident = shape.table_sql[table]
        res, reason = runner.run(f"SELECT 1 FROM {ident} LIMIT 1",
                                 f"{EMPTY} on {table}")
        if res is None:
            return finding("not_verified", reason)
        if res.row_count:
            with_rows.append(table)
    metrics = {"rows": result.row_count, "tables_with_rows": with_rows}
    if total:
        metrics["covered_rows"] = 0
    if not with_rows:
        return finding("pass", "no rows, and the tables it reads are empty "
                       "too", metrics=metrics)
    have = f"{', '.join(with_rows)} {'has' if len(with_rows) == 1 else 'have'} rows"
    why = (f"the total covers no rows, though {have}" if total else
           f"the query returned 0 rows, though {have}: a filter or join "
           "removes everything")
    if plan is not None:
        from truequery import answercheck as AC
        text, more = AC.filter_diagnosis(plan, runner, pii or (lambda _t: set()))
        if text:
            why += f"; {text}"
            metrics.update(more)
    return finding("fail", why, TOTAL_FIX if total else EMPTY_FIX, metrics)


def check_all_null(result, target, connection) -> ResultFinding:
    def finding(status, why, fix="", metrics=None):
        return ResultFinding(ALL_NULL, "warning", status, target, connection,
                             why, fix, metrics or {})
    if result.row_count == 0:
        return finding("not_applicable", "no rows to look at")
    nulls = [col for i, col in enumerate(result.columns)
             if all(row[i] is None for row in result.rows)]
    scope = (f"in the first {_rows(result.row_count)}" if result.truncated
             else f"across {_rows(result.row_count)}")
    metrics = {"columns": nulls, "rows": result.row_count,
               "truncated": result.truncated}
    if nulls:
        return finding("fail", f"{', '.join(nulls)} "
                       f"{'is' if len(nulls) == 1 else 'are'} 100% NULL {scope}",
                       "check the column's source and join (a NULL-side "
                       "column of an outer join, a column that's never filled, "
                       "a SUM over no rows); ask the user if it's expected",
                       metrics)
    return finding("pass", "no column all NULL", metrics=metrics)


def empty_mode(expect_rows: bool, allow_empty: bool,
               assertion_file: bool) -> str:
    """"check" (the default: an agent that runs a query is answering a
    question), or why the empty-result check is skipped."""
    if expect_rows:
        return "check"
    if allow_empty:
        return "allow_empty"
    if assertion_file:
        return "tests"
    return "check"


def is_assertion_path(rel: str | None) -> bool:
    """A file under a folder named `tests` or `test`, where dbt and most
    projects keep zero-row assertion queries."""
    if not rel:
        return False
    parts = rel.replace("\\", "/").split("/")[:-1]
    return any(p.lower() in ("tests", "test") for p in parts)


def run_checks(adapter, sql: str, result, *, target: str, connection: str,
               contract_keys: dict, grains=None,
               dataset: str | None, expect_rows: bool, max_rows: int,
               timeout_ms: int, started: float,
               metrics=None, allow_empty: bool = False,
               assertion_file: bool = False,
               contracts: dict | None = None,
               reconcile: list | None = None,
               count_star: bool = False,
               declared_clears: list | None = None) -> tuple[list, list]:
    """(findings, extra query records as a ProbeLog, whose `summary` has the
    probe count and time). `started` is when the original
    query began, so the extra queries use what's left of the time cap.
    `grains` is [(columns, declaration id or None)]: a grain a contract
    declares (its id, `contract:<dataset>:key`) and one given with
    `--grain` (None) each get their own check. `metrics` is [(name, metric
    or None, its dataset's contract or None, linked by name)]: each runs
    `result/metric-reconciles`, with the id `metric:<name>`. `contracts`
    tell which columns are pii (their values are never shown). `reconcile`
    is `declared_reconciles(...)`: each entry runs as
    `result/row-reconciliation`, with the id
    `contract:<dataset>:reconciles_with:<against>`. With `count_star` (the
    static checks flagged `sql/count-star-after-left-join`), the joins it
    flagged are looked up for a key (`check_count_star`).
    `declared_clears` are the static findings a declared key alone kept
    quiet (engine's `declared_clears`): each is decided on the data
    (`check_declared_clears`)."""
    from dataclasses import replace
    from truequery import answercheck as AC
    from truequery import declared as D
    dialect = adapter.dialect
    shape = parse_shape(sql, dialect)
    runner = Runner(adapter, dialect, max_rows, timeout_ms, started)
    runner.adopt(getattr(contract_keys, "catalog", None))
    pii_cache: dict = {}

    # A file that builds a dataset: what that dataset's contract marks, and
    # the columns it is made of, aren't shown either.
    built = frozenset() if contracts is None else piimask.feeds(
        sql, dialect, frozenset(contract_pii(contracts, names)) if (
            names := builds(contracts, target, dataset)) else frozenset())

    def pii(label: str) -> set[str]:
        bare = label.rpartition(".")[2]
        if bare.lower() not in pii_cache:
            pii_cache[bare.lower()] = (
                piimask.every_name(unreliable(contracts))
                if marks_unreadable(contracts)
                else set() if contracts is None
                else built if built is EVERY_NAME
                else contract_pii(contracts, [label, bare]) | built)
        return pii_cache[bare.lower()]
    catalog = AC.catalog_for(adapter, shape.tables)
    plan = AC.plan_query(sql, dialect, catalog)
    # The metrics run first, so the automatic checks can't use up the
    # budget before them; they are still listed last.
    metric_findings = []
    for metric in metrics or []:
        from truequery import resultmetric
        name, spec, contract = metric[:3]
        found = resultmetric.check_metric(
            runner, sql, result, name=name, metric=spec, contract=contract,
            target=target, connection=connection,
            auto=len(metric) > 3 and bool(metric[3]))
        metric_findings.append(replace(found, metrics={
            **found.metrics, "declaration": D.metric_id(name)}))
    counted: list = []
    deferred: list = []
    fanout = check_fanout(shape, runner, contract_keys, target, connection,
                          counted, deferred)
    findings: list = []
    if not grains:
        findings.append(check_grain(result, runner, sql, None, target,
                                    connection))
    for cols, decl in grains or []:
        found = check_grain(result, runner, sql, cols, target, connection)
        if decl:
            found = replace(found, metrics={**found.metrics,
                                            "declaration": decl})
        findings.append(found)
    empty = check_empty(result, runner, shape,
                        empty_mode(expect_rows, allow_empty, assertion_file),
                        target, connection, plan=plan, pii=pii)
    findings.append(empty)
    findings.append(check_all_null(result, target, connection))
    # An answer with no rows (or a total over none): every listed value that
    # no row holds may be the cause, so none is quieted as an alternative.
    nothing = result.row_count == 0 or empty.status == "fail"
    findings += AC.check_values(plan, runner, pii, target, connection, catalog,
                                quiet_alternatives=not nothing)
    findings += AC.check_null_inputs(plan, runner, target, connection,
                                     nothing=nothing)
    findings += metric_findings
    # What the owner declared in reconciles_with runs last, on what the
    # checks above left of the budget and the time cap: it can never keep
    # them from running (each comparison can take several queries).
    if reconcile:
        from truequery import reconcile as RN
        findings += RN.cite_once([
            replace(f, metrics={**f.metrics, "declaration": D.reconciles_id(
                plan["dataset"], plan["entry"]["against"])})
            for plan in reconcile
            for f in [RN.check_declared(
                runner, sql, plan, target=target, connection=connection,
                contracts=contracts or {}, columns=result.columns)]])
    # The CTEs, derived tables and set-operation branches are our own
    # extra guesses: they run on what is left, after everything above.
    check_deferred(deferred, runner, contract_keys, target, connection,
                   counted, fanout)
    findings = fanout + findings
    # COUNT(*) over an outer join: one decision on the data for the whole
    # query, whether the static rule flagged it or a declared key kept it
    # quiet offline (fix round 4: two counts, never a key).
    star_clears = [c for c in declared_clears or [] if c["rule"] == COUNT_STAR]
    verdicts = (count_star_on_data(sql, runner)
                if count_star or star_clears else [])
    if star_clears:
        # A declared key kept it quiet offline: the data decides, and a
        # COUNT(*) the static rule flagged beside it is in the same verdict.
        findings += check_declared_count_star(star_clears[0], sql, runner, target,
                                              connection, verdicts)
    elif count_star:
        findings += check_count_star(sql, runner, contract_keys, target, connection,
                                     verdicts)
    if declared_clears:
        findings += check_declared_clears(declared_clears, runner, target,
                                          connection, contract_keys)
    if counted:
        from truequery import joinedrows
        joinedrows.settle(findings, counted, runner, contract_keys, catalog)
    return findings, runner.log()


def plan_grains(declared: list, flag: list | None) -> list:
    """[(columns, id or None)]: every declared grain (deduplicated by id),
    then the `--grain` one unless a declared grain has the same columns."""
    out, seen = [], set()
    for cols, decl in declared:
        if cols and decl not in seen:
            seen.add(decl)
            out.append((list(cols), decl))
    if flag:
        low = [c.lower() for c in flag]
        if not any([c.lower() for c in cols] == low for cols, _ in out):
            out.append((list(flag), None))
    return out


def plan_metrics(flag: tuple | None, linked: list) -> list:
    """The `--metric` one first, then every metric linked by an output
    column's name that isn't the same metric."""
    out = [flag] if flag is not None else []
    names = {str(m[0]).lower() for m in out}
    for m in linked:
        if str(m[0]).lower() not in names:
            names.add(str(m[0]).lower())
            out.append(m)
    return out


def contract_keys(contracts: dict) -> dict[str, list[list[str]]]:
    """{table (lowercase): [key, ...]} from confirmed contracts only."""
    from truequery.project import is_draft_contract
    out: dict[str, list[list[str]]] = {}
    for table, contract in contracts.items():
        if is_draft_contract(contract):
            continue
        keys = [k if isinstance(k, list) else [k]
                for k in contract.get("keys") or []]
        keys = [[str(c) for c in k] for k in keys if k]
        if keys:
            out[str(table).lower()] = keys
    return out


def _output_names(sql: str, dialect: str) -> set[str]:
    """The lowercase names of a query's output columns (its first SELECT
    for a set operation); empty when it doesn't parse."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001 - best effort
        return set()
    while isinstance(tree, exp.SetOperation):
        tree = tree.this
    if not isinstance(tree, exp.Select):
        return set()
    return {e.alias_or_name.lower() for e in tree.expressions
            if e.alias_or_name}


def built_by_contract(contracts: dict, rel: str | None) -> dict | None:
    """The confirmed contract whose `built_by` lists `rel` (the first, by
    dataset name, if several do)."""
    from truequery import project as P
    if not rel:
        return None
    for table in sorted(contracts):
        contract = contracts[table]
        listed = contract.get("built_by")
        if (isinstance(listed, list) and rel in listed
                and not P.is_draft_contract(contract)):
            return contract
    return None


def contract_name(contract: dict, fallback: str = "") -> str:
    return str(contract.get("dataset") or contract.get("table") or fallback)


@dataclass
class Facts:
    """What contracts/ and metrics/ declare for one query, flags aside.
    `grain`: {cols, decl, dataset, link ("built_by" | "name"), source} or
    None; `metrics`: [(name, spec, contract, True)]; `skip`: why a file
    named after a dataset isn't held to its key (built_by leaves it out,
    the contract is a draft or not valid), or None."""
    grain: dict | None = None
    metrics: list = field(default_factory=list)
    skip: str | None = None


def file_contract(root: str, sql: str, dialect: str, rel: str | None,
                  contracts: dict) -> tuple[dict | None, str, str | None]:
    """(contract, link, skip): the confirmed contract a `.sql` file builds,
    how it is linked ("built_by" or "name"), and, when none, why a file
    named after a dataset isn't linked (or None). The rules are
    `auto_facts`' (grain) and `declared_reconciles`' alike."""
    import os
    from truequery import project as P
    stem, ext = os.path.splitext(os.path.basename(rel or ""))
    skip = None
    if not rel or ext.lower() != ".sql":
        return None, "", None
    contract, link = built_by_contract(contracts, rel), "built_by"
    if contract is None and not is_assertion_path(rel):
        link = "name"
        contract = dataset_contract(contracts, stem)
        if contract is not None and contract.get("built_by") is not None:
            skip = (f"built_by in the {contract_name(contract, stem)} contract "
                    "does not list this file, so no grain was checked against "
                    "its key" + (" and its reconciles_with comparisons didn't "
                                 "run" if contract.get("reconciles_with")
                                 else ""))
            contract = None  # declared: only the listed files build it
        if contract is not None:
            try:
                reads = {t.split(".")[-1].strip('"`[]').lower()
                         for t in P.referenced_tables(sql, dialect)}
            except Exception:  # noqa: BLE001 - best effort
                reads = set()
            if stem.lower() in reads:
                contract = None
        elif skip is None:
            skip = _unusable_contract(root, stem)
    if contract is not None and P.is_draft_contract(contract):
        return None, link, (
            f"the {contract_name(contract, stem)} contract is a draft "
            "(status: draft or an unconfirmed grain), so its key isn't used "
            "as the grain" + (" and its reconciles_with comparisons don't run"
                              if contract.get("reconciles_with") else ""))
    return contract, link, skip


def declared_reconciles(root: str, sql: str, dialect: str, rel: str | None,
                        contracts: dict) -> list[dict]:
    """The `reconciles_with` entries declared in the contract this file
    builds (`built_by`, or named after its dataset: `file_contract`), as
    plans for `reconcile.check_declared`. A flag never turns them off."""
    from truequery import project as P
    contract, link, _ = file_contract(root, sql, dialect, rel, contracts)
    entries = (contract or {}).get("reconciles_with") or []
    if not entries:
        return []
    name = contract_name(contract)
    try:
        path = P.declaration_source(root, "contract", name)
    except Exception:  # noqa: BLE001 - wording only
        path = None
    # The same test the waivers use for an exception: the declaring file
    # differs from git's HEAD or changed during the agent session.
    try:
        from truequery import hook
        uncommitted = bool(path) and path in hook.declared_change_paths(root)
    except Exception:  # noqa: BLE001 - unknown: not marked
        uncommitted = False
    first = (contract.get("keys") or [None])[0]
    first = [first] if isinstance(first, str) else list(first or [])
    return [{"root": root, "dataset": name, "contract_path": path or "contracts/",
             "uncommitted": uncommitted,
             "link": link, "columns": contract.get("columns") or {},
             "keys": list(e.get("keys") or first), "entry": e}
            for e in entries if isinstance(e, dict)]


def auto_facts(root: str, sql: str, dialect: str, rel: str | None,
               contracts: dict) -> Facts:
    """What contracts/ and metrics/ declare for this query. Flags never
    change it: a flag adds a check, it never replaces a declared one.

    - Grain, declared link: a `.sql` file a confirmed contract lists under
      `built_by:` is held to that contract's first key (even when it reads
      a table of the same name: the link is declared).
    - Grain, by name: otherwise a `.sql` file named after a confirmed
      contract's dataset (`orders_daily.sql` and `dataset: orders_daily`)
      is held to that contract's first key. Not when the contract has
      `built_by:` (then only the files it lists build it), not for a file
      under `tests/` (assertions), and not when the file reads a table of
      that name: then it queries the dataset, it doesn't build it.
    - Metrics: each metric a query's output column is named after (`...
      AS net_revenue`), on a table the query reads, is compared with it."""
    import os
    from truequery import declared as D
    from truequery import project as P
    facts = Facts()
    contract, link, facts.skip = file_contract(root, sql, dialect, rel,
                                               contracts)
    if contract is not None:
        stem = os.path.splitext(os.path.basename(rel or ""))[0]
        name = contract_name(contract, stem)
        keys = contract_keys({name: contract}).get(name.lower())
        if keys:
            try:
                source = P.declaration_source(root, "contract", name)
            except Exception:  # noqa: BLE001 - wording only
                source = None
            facts.grain = {"cols": list(keys[0]), "decl": D.key_id(name),
                           "dataset": name, "link": link,
                           "source": source or "contracts/"}
    try:
        metrics = P.load_metrics_reporting(root, contracts)[0]
    except Exception:  # noqa: BLE001 - a broken metrics/ isn't this check's
        metrics = {}
    names = _output_names(sql, dialect) if metrics else set()
    if names:
        tables = P.referenced_tables(sql, dialect)
        for name, spec in sorted(P.metrics_for_tables(
                tables, contracts, metrics).items()):
            if name.lower() in names:
                facts.metrics.append((str(spec.get("metric")), spec,
                                      dataset_contract(
                                          contracts,
                                          str(spec.get("dataset") or "")),
                                      True))
    return facts


def _unusable_contract(root: str, stem: str) -> str | None:
    """Why contracts/<stem>.yaml, which this file is named after, gives
    no key: it is not valid. None when there is no such file."""
    import os
    from truequery import project as P
    for ext in (".yaml", ".yml"):
        rel = f"contracts/{stem}{ext}"
        if not os.path.isfile(os.path.join(root, rel)):
            continue
        try:
            _, problems = P.load_contracts_reporting(root)
        except Exception:  # noqa: BLE001 - wording only
            return None
        for problem in problems:
            if problem.startswith(rel + ":"):
                why = problem[len(rel) + 1:].strip()
                return (f"{rel}, which this file is named after, is not valid "
                        f"({why}), so its key wasn't used as the grain"
                        + (" and its reconciles_with comparisons didn't run"
                           if _declares_reconciles(os.path.join(root, rel))
                           else ""))
    return None


def _declares_reconciles(path: str) -> bool:
    """Whether a contract file that doesn't load still has a top-level
    `reconciles_with:` (wording only: what didn't run)."""
    try:
        with open(path, encoding="utf-8") as handle:
            return any(line.startswith("reconciles_with:") for line in handle)
    except (OSError, UnicodeDecodeError):
        return False


def built_by_hint(dataset: str, source: str) -> str:
    # No apostrophes: the hook shortens quoted text, and two of them in a
    # message read as one long literal.
    return (f"if this file does not build {dataset}, ask the user (the data's "
            f"owner) to declare the files that do with `built_by:` in "
            f"{source} (not an ignore)")


def note_auto(checks: list, facts: Facts, flag_metric: str | None = None
              ) -> list:
    """Say where a declared grain or a linked metric came from, with its
    id in the same parentheses. A grain found by the file's name whose key
    isn't in the result is not applicable: the file may not build that
    dataset after all (`built_by:` in the contract says which files do).
    A file `built_by` lists is declared to build it: its grain is checked
    as is."""
    from dataclasses import replace
    grain = facts.grain or {}
    linked = {str(m[0]).lower() for m in facts.metrics} - {
        str(flag_metric or "").lower()}
    out = []
    for c in checks:
        decl = (c.metrics or {}).get("declaration")
        if c.rule == GRAIN and grain and decl == grain["decl"]:
            ds, source = grain["dataset"], grain["source"]
            if grain["link"] == "built_by":
                c = replace(c, why=f"{c.why} (grain from the {ds} contract, "
                                   f"{decl}: its built_by lists this file)")
            elif c.status == "not_verified" and c.why.startswith(
                    "the result has no column"):
                c = replace(c, status="not_applicable", why=(
                    f"the result doesn't return the key of the {ds} contract "
                    f"this file is named after ({', '.join(grain['cols'])}"
                    "), so its grain wasn't checked; "
                    + built_by_hint(ds, source).replace(" (not an ignore)",
                                                        "")))
            else:
                c = replace(c, why=f"{c.why} (grain from the {ds} contract, "
                                   f"{decl}: the file is named after it)")
                if c.status == "fail":
                    c = replace(c, fix=f"{c.fix}; {built_by_hint(ds, source)}")
        elif (c.rule == GRAIN and facts.skip and c.status == "not_applicable"
                and c.why.startswith("no grain was given")):
            c = replace(c, why=facts.skip)
        elif (c.rule == FANOUT and grain
                and c.why.endswith("pass --grain)")):
            c = replace(c, why=c.why.replace(
                "pass --grain)", f"done here from the {grain['dataset']} "
                "contract)"))
        elif (c.rule == METRIC and decl and c.metrics.get("metric")
                and str(c.metrics["metric"]).lower() in linked
                and decl.startswith("metric:")):
            c = replace(c, why=f"{c.why} ({decl}, linked: an output column "
                               "has its name)")
        out.append(c)
    return out


def dataset_contract(contracts: dict, name: str) -> dict | None:
    for table, contract in contracts.items():
        if name.lower() in {str(table).lower(),
                            str(contract.get("dataset") or "").lower(),
                            str(contract.get("table") or "").lower()}:
            return contract
    return None


# -- session.json: the loop -----------------------------------------------------
def record_attempt(entry: dict | None, sha: str, open_findings: list[str],
                   now: str) -> dict:
    """The next result_checks entry for a target. A new SQL text is a new
    attempt; re-running the same text doesn't use one up. The cap is
    reached on the RETRY_CAP-th attempt that still fails. An entry whose
    last check is more than IDLE_RESET_MINUTES old starts again from 1, so
    runs without hooks (a terminal, MCP) never stay capped for good."""
    if isinstance(entry, dict) and is_idle(entry.get("checked_at"), now):
        entry = None
    attempts = 1
    if isinstance(entry, dict) and isinstance(entry.get("attempts"), int):
        attempts = entry["attempts"] + (entry.get("sql_sha256") != sha)
    return {"sql_sha256": sha, "attempts": attempts,
            "open_findings": sorted(set(open_findings)),
            "cap_reached": bool(open_findings) and attempts >= RETRY_CAP,
            "checked_at": now}


def is_idle(checked_at, now: str) -> bool:
    """True when `checked_at` is more than IDLE_RESET_MINUTES before `now`.
    An unreadable time counts as idle (start again rather than stay capped)."""
    from datetime import datetime, timedelta
    try:
        then = datetime.fromisoformat(str(checked_at))
        return datetime.fromisoformat(now) - then > timedelta(
            minutes=IDLE_RESET_MINUTES)
    except (TypeError, ValueError):
        return True


def shown_attempt(attempts) -> int:
    """The attempt number to show: never past the cap."""
    return min(attempts, RETRY_CAP) if isinstance(attempts, int) else 1


# -- the result table (stdout only) and the catalog list -------------------------
def contract_pii(contracts: dict, tables: list[str] | None) -> set[str]:
    """Lowercase column names marked pii in the contracts for `tables`
    (every contract when the tables aren't known), a second contract for the
    same table included. A contract with a mistake is in `unreadable`."""
    from truequery.assertions import _pii_columns
    from truequery.contract_v2 import dataset_names
    wanted = None if tables is None else {t.lower() for t in tables}
    out: set[str] = set()
    for table, contract in contracts.items():
        names = {str(table).lower()} | dataset_names(contract)
        if wanted is None or names & wanted:
            out |= _pii_columns(contract)
    for raw in getattr(contracts, "left_out", ()):
        if wanted is None or dataset_names(raw) & wanted:
            out |= _pii_columns(raw)
    return out


def marks_unreadable(contracts) -> list[str]:
    """The contracts that can't be read, or that mark personal columns and
    have a mistake. When there is one, every value is treated as marked."""
    return getattr(contracts, "unreadable", [])


def unreliable(contracts) -> str:
    return (f"the pii marks of {', '.join(marks_unreadable(contracts))} can't "
            "be read, or can't be relied on while the file has a mistake")


def hidden_why(contracts) -> str:
    from truequery import project
    how = ("put the file itself there" if all(
        rel.endswith(project.LINK_OUT) for rel in marks_unreadable(contracts))
        else "fix it (`truequery contract validate` says what is wrong)")
    return (f"every value is hidden: {unreliable(contracts)}. Ask the user to "
            f"{how}; don't remove a mark to see the values")


def builds(contracts: dict, rel: str | None, dataset: str | None = None) -> list[str]:
    """Names of the datasets the file `rel` builds (named after one, or in
    its `built_by`), whose marks then count for the file's own output."""
    out = [dataset] if dataset else []
    if rel and rel.lower().endswith(".sql"):
        out.append(rel.replace("\\", "/").rpartition("/")[2][:-4])
        contract = built_by_contract(contracts, rel)
        if contract is not None:
            out.append(str(contract.get("dataset") or contract.get("table")))
    return out


def _traced(sql: str, dialect: str, contracts, building) -> tuple:
    """(the query's output columns, each marked or not, or None; names that
    are marked whatever they are read from)."""
    built = frozenset(contract_pii(contracts, building)) if building else frozenset()
    return piimask.trace(
        sql, dialect, lambda name: contract_pii(contracts, [name])), built


def masked_columns(sql: str, dialect: str, columns, contracts: dict,
                   building: list[str] | None = None) -> set[int]:
    """Indexes of result columns to show as <pii>: those that hold a marked
    column of a table the query reads, or have its name (see `piimask`), and
    those a dataset this file builds marks by name. A query that can't be followed has every
    column masked when any contract marks one; so has every query with a
    contract whose marks can't be read."""
    everything = set(range(len(columns)))
    if marks_unreadable(contracts):
        return everything
    if not contract_pii(contracts, None):
        return set()
    traced, built = _traced(sql, dialect, contracts, building)
    if traced is None:
        return everything
    return piimask.positions(traced, columns) | piimask.by_name(
        sql, dialect, columns, lambda name: contract_pii(contracts, [name])) | {
        i for i, c in enumerate(columns) if str(c).lower() in built}


def masked_keys(sql: str, dialect: str, keys, contracts: dict,
                building: list[str] | None = None) -> bool:
    """Whether a key column of `sql`'s output is marked pii."""
    if marks_unreadable(contracts):
        return True
    if not contract_pii(contracts, None):
        return False
    traced, built = _traced(sql, dialect, contracts, building)
    return traced is None or bool(piimask.by_name(
        sql, dialect, keys, lambda name: contract_pii(contracts, [name]))) or any(
        k in built or piimask.says(traced, k)
        for k in (str(key).lower() for key in keys))


def hidden_keys(sides, dialect: str, keys, contracts: dict) -> bool | str:
    """Whether example keys of these two sides are hidden, or why when it
    isn't a mark that hides them."""
    if marks_unreadable(contracts):
        return unreliable(contracts)
    return any(masked_keys(side.sql, dialect, keys, contracts,
                           builds(contracts, side.label)) for side in sides)


def _cell(value) -> str:
    if value is None:
        return "NULL"
    text = str(value).replace("\r", "\\r").replace("\n", "\\n").replace(
        "\t", "\\t")
    return text if len(text) <= CELL_WIDTH else text[:CELL_WIDTH - 1] + "…"


def shown_rows(result, masked: set[int]) -> list[list]:
    """The first RESULT_ROWS rows, pii columns replaced (for `--json --rows`)."""
    return [[PII_MASK if i in masked else v for i, v in enumerate(row)]
            for row in result.rows[:RESULT_ROWS]]


def render_result_table(result, masked: set[int], contracts=None) -> str:
    """A plain-text table of what the query returned: the column names,
    then at most RESULT_ROWS rows."""
    n = result.row_count
    shown = min(len(result.rows), RESULT_ROWS)
    if n > shown:
        title = f"Result: first {shown} of {n:,} rows"
    else:
        title = f"Result: {n:,} row" + ("" if n == 1 else "s")
    if result.truncated:
        title += " (truncated at max_rows)"
    if masked and marks_unreadable(contracts):
        title += f"; {hidden_why(contracts)}"
    elif masked:
        title += (f"; {PII_MASK} = a column a contract marks pii, or one "
                  "that can't be told apart from it")
    header = [str(c) for c in result.columns]
    body = [[PII_MASK if i in masked else _cell(v) for i, v in enumerate(row)]
            for row in result.rows[:RESULT_ROWS]]
    widths = [max([len(h)] + [len(r[i]) for r in body])
              for i, h in enumerate(header)]

    def line(cells):
        return " | ".join(c.ljust(w) for c, w in zip(cells, widths)).rstrip()
    lines = [title, line(header), "-+-".join("-" * w for w in widths)]
    lines += [line(r) for r in body]
    return "\n".join(lines)


def catalog_line(adapter, name: str, kind: str,
                 tables: list[str] | None = None) -> str:
    """`TABLES on <name> (<kind>): t(col type key, ...), ...` from the
    catalog only (no scans). Raises the adapter's error when it can't."""
    metas = adapter.introspect_schema(tables=tables or None)
    parts = []
    for meta in metas[:CATALOG_TABLES]:
        sch, _, tbl = meta.relation.rpartition(".")
        label = tbl if sch in ("", "main") else meta.relation
        keys = {c.lower() for c in meta.primary_key}
        cols = ", ".join(
            f"{c.name} {c.native_type.lower()}"
            + (" key" if c.name.lower() in keys else "") for c in meta.columns)
        parts.append(f"{label}({cols})")
    text = f"TABLES on {name} ({kind}): " + (", ".join(parts) or "none")
    if len(metas) > CATALOG_TABLES:
        text += (f", … and {len(metas) - CATALOG_TABLES} more: pass --target "
                 "to narrow")
    return text
