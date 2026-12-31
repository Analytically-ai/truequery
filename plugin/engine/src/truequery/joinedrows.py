"""When COUNT over repeated rows is right (`result/join-fanout`).

The fan-out check measures that a table's rows repeat after a join. SUM and
AVG over that table are then wrong, and so, usually, is a COUNT of its key.
But when the WHERE picks one row of the table (`WHERE u.name = 'Ann'`), or
the query groups by its key, COUNT(u.id) is how people write "count the
joined rows": the usual fix, COUNT(DISTINCT u.id), could only answer 1.

`settle` turns such a finding into a pass that says what was counted, when
the query and the data both show it. It runs after every other check, asks
at most MAX_QUERIES extra queries for each SELECT the fan-out check
measured (the main query, a CTE, a derived table, a set-operation branch),
all within the result checks' budget, and leaves the finding as it was
when one can't run. Its queries return counts only.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from sqlglot import exp

from truequery import resultcheck as RC
from truequery.checks.sql import _conjuncts, _unparen

MAX_QUERIES = 3
PICKED = "one row picked"
GROUPED = "grouped by its key"


@dataclass
class Case:
    """One measured fan-out: its place in the findings, the query, the
    table whose rows repeat, and what the counting query returned."""
    index: int
    shape: object
    alias: str
    name: str
    node: exp.Expression
    key: tuple[str, ...]
    aggs: list
    joined: int
    distinct: int
    # " per group", " per partition" (a window) or "": None reads the
    # query's GROUP BY.
    per: str | None = None
    # A window measure's PARTITION BY list (its groups); None: GROUP BY.
    partition: list | None = None
    # (key, source, metrics) of another key of the table that the GROUP BY
    # holds when the counted key isn't held (review S10); set by `_sign`.
    group_key: tuple | None = None


class _Data:
    """What a case may ask: the catalog, declared keys, and a few queries."""

    def __init__(self, runner, contract_keys: dict, catalog: dict):
        self.runner, self.contract_keys = runner, contract_keys
        self.catalog = catalog
        self.spent: dict = {}   # queries asked per scope (one SELECT)
        self.scope = None

    def counts(self, sql: str, name: str) -> tuple[int, ...] | None:
        runner = self.runner
        spent = self.spent.get(self.scope, 0)
        if spent >= MAX_QUERIES or runner.attempts >= runner.max_probes \
                or runner.left_ms() < 1:
            return None
        self.spent[self.scope] = spent + 1
        res, _ = runner.run(sql, f"{RC.FANOUT} on {name}: what COUNT counts")
        return None if res is None else tuple(int(v or 0) for v in res.rows[0])


def settle(findings: list, cases: list, runner, contract_keys: dict,
           catalog: dict) -> None:
    data = _Data(runner, contract_keys, catalog)
    for case in cases:
        data.scope = id(case.shape)   # MAX_QUERIES per SELECT measured
        found = findings[case.index]
        kind = _sign(case, data)
        ratio = _under_conditional_count(case, data)
        source = _row_source(case, data) if kind or ratio else None
        if source is None:
            continue
        fmetrics = getattr(found, "metrics", None) or {}
        gkey, gsource, gmetrics = case.group_key or (
            case.key, fmetrics.get("key_source"), fmetrics)
        declared = kind is not None and gsource in (RC.CONTRACT, RC.DBT)
        if kind and (declared and kind == GROUPED
                     or _confirmed(case, kind, data)):
            if declared:
                # A key a contract or dbt test declares clears this finding
                # only once the data confirms it (one counting query inside
                # the budget). For GROUPED that check is the whole
                # confirmation. A key that doesn't hold leaves the finding
                # (raised as declared) and says so; a check that can't run
                # is a warning: never a pass.
                metrics, why = RC.confirm_clear(
                    data.runner, case.name, case.node, gkey, gsource,
                    {**gmetrics, "key_source": gsource})
                if why:
                    if case.group_key is not None:
                        continue   # the finding stays as it was measured
                    findings[case.index] = RC.clear_refused(
                        found, case.name, case.key, metrics, why)
                    continue
                gmetrics = {**gmetrics, **metrics}
                if case.group_key is None:
                    found = replace(found, metrics={**found.metrics, **metrics})
            group = "group" if case.partition is None else "partition"
            how = (f"each {group} is one {case.name} row" if kind == GROUPED
                   else f"the WHERE picks one {case.name} row")
            if case.group_key is not None:
                how += f": {', '.join(gkey)} is also a key of {case.name}"
            findings[case.index] = replace(
                found, status="pass", fix="",
                why=f"{found.why.partition(':')[0]} ({case.joined:,} joined "
                    f"rows for {case.distinct:,} distinct {case.name} "
                    f"({', '.join(case.key)})"
                    f"{_per(case)}) and "
                    f"{_counted(case)}, one per {source} row ({how})"
                    + RC.key_note(gkey, gmetrics),
                metrics={**found.metrics, "counts_joined_rows": kind,
                         **({"group_key": list(gkey),
                             "group_key_source": gsource,
                             "group_key_check": {
                                 k: gmetrics[k] for k in (
                                     "reconfirmed", "rows_now", "measured_at",
                                     "measured_rows") if k in gmetrics}}
                            if case.group_key is not None else {})})
        elif ratio:
            findings[case.index] = replace(found, fix=(
                f"{found.fix}; or, if the ratio is about the joined rows and "
                f"not about {case.name} rows, write COUNT(*)"))


def _per(case: Case) -> str:
    if case.per is not None:
        return case.per
    return " per group" if case.shape.grouped else ""


# -- the sign in the query, and what the data has to confirm ----------------------
def _sign(case: Case, data) -> str | None:
    """None too for a COUNT in a ratio: COUNT(*) / COUNT(u.id) per user, or
    SUM(o.amount) / COUNT(u.id), may well mean to divide by users."""
    if any(_key_column(a, case, data) is None
           or a.find_ancestor(exp.Div, exp.IntDiv, exp.SafeDivide)
           for a in case.aggs):
        return None
    if _grouped_by_key(case, data):
        return GROUPED
    other = _grouped_key(case, data)
    if other is not None:
        case.group_key = other
        return GROUPED
    if _pins(case, data) and (case.shape.grouped or case.partition
                              or case.distinct == 1):
        return PICKED
    return None


def _grouped_key(case: Case, data):
    """(key, source, metrics) of another key of the table that the GROUP BY
    (or PARTITION BY) holds, when the key the COUNT counts isn't held: each
    group is still one row of the table (review S10). A measured key comes
    re-confirmed (`usable_key`), or not at all."""
    if case.partition is None and case.shape.select.args.get("group") is None:
        return None

    def held(key) -> bool:
        return RC._groups_hold_key(case.shape, case.alias, key, case.partition)
    key, source, metrics, unsure = RC.usable_key(
        case.name, case.node, data.contract_keys, data.runner,
        lambda k: 0 if held(k) else 1)
    if not key or unsure or tuple(key) == tuple(case.key) or not held(key):
        return None
    return tuple(key), source, metrics


def _confirmed(case: Case, kind: str, data) -> bool:
    """Grouped: the key really is unique in the table (a declared key may
    not be). Picked: the conditions match one row of the whole table, and
    their columns mostly tell its rows apart (fewer than two rows per
    value): a name does, a plan or a country that happens to have one row
    doesn't."""
    table = case.node.copy()
    table.set("joins", None)
    dialect = data.runner.dialect
    source = table.sql(dialect=dialect)
    pins = _pins(case, data) if kind == PICKED else []
    key = case.group_key[0] if case.group_key and kind == GROUPED else case.key
    columns = [col.copy() for col, _ in pins] or [
        exp.column(exp.to_identifier(k)) for k in key]
    listed = ", ".join(exp.alias_(c, f"_tq_c{i}").sql(dialect=dialect)
                       for i, c in enumerate(columns))
    where = " AND ".join(exp.paren(cond.copy()).sql(dialect=dialect)
                         for _, cond in pins)
    counts = data.counts(
        f"SELECT (SELECT COUNT(*) FROM {source}"
        f"{' WHERE ' + where if where else ''}) AS picked, "
        f"(SELECT COUNT(*) FROM {source}) AS table_rows, "
        f"(SELECT COUNT(*) FROM (SELECT DISTINCT {listed} FROM {source}) "
        "AS _tq_d) AS value_count", case.name)
    if counts is None:
        return False
    picked, rows, values = counts
    return rows == values if kind == GROUPED else (
        picked == 1 and rows < 2 * values)


def _grouped_by_key(case: Case, data) -> bool:
    """GROUP BY (or a window's PARTITION BY) holds the table's whole key."""
    if case.partition is not None:
        exprs = case.partition
    else:
        group = case.shape.select.args.get("group")
        if group is None or any(v for k, v in group.args.items()
                                if k != "expressions"):
            return False   # WITH ROLLUP adds a row over every group
        exprs, _ = RC._group_exprs(case.shape.select)
    held = {e.name.lower() for e in map(_unparen, exprs or [])
            if isinstance(e, exp.Column) and _owner(e, case, data) == case.alias}
    return {k.lower() for k in case.key} <= held


def _pins(case: Case, data) -> list:
    """(column, condition) for each top-level AND condition of the WHERE
    that sets a column of the table equal to one literal."""
    where = case.shape.select.args.get("where")
    out = []
    for cond in _conjuncts(where.this if where is not None else None):
        if isinstance(cond, exp.EQ):
            pairs = ((cond.this, cond.expression), (cond.expression, cond.this))
        elif isinstance(cond, exp.In) and len(cond.expressions) == 1 \
                and not cond.args.get("query"):
            pairs = ((cond.this, cond.expressions[0]),)
        else:
            continue
        for col, value in pairs:
            col = _unparen(col)
            if isinstance(col, exp.Column) and _is_literal(value) \
                    and _owner(col, case, data) == case.alias:
                out.append((col, cond))
                break
    return out


# -- which table the joined rows are rows of ----------------------------------------
def _row_source(case: Case, data) -> str | None:
    """The other table whose rows the joined rows are, each once, or None.
    It is the one table joined on the repeated table's whole key. With more
    tables in the query the data has to show that its own key doesn't
    repeat: a second one-to-many join (the items of each order) repeats it.
    A CTE or subquery doesn't count: its rows may already repeat, and
    nothing here shows it. Nor does a table an outer join can leave NULL:
    there, a row with no match is counted as one."""
    others = [a for a in case.shape.sources if a != case.alias]
    joined = [a for a in others if _joined_on_key(case, a, data)]
    if len(joined) != 1 or joined[0] in _nullable(case.shape.select):
        return None
    name, node = case.shape.sources[joined[0]]
    if name is None:
        return None
    if len(others) > 1:
        # A measured key is re-confirmed first; one that isn't settles nothing.
        key, _, _, unsure = RC.usable_key(name, node, data.contract_keys,
                                          data.runner)
        if not key or unsure or data.counts(RC.fanout_sql(
                case.shape, joined[0], key, data.runner.dialect,
                case.partition), case.name) != (case.joined, case.joined):
            return None
    return f"{name} ({joined[0]})" if name == case.name else name


def _joined_on_key(case: Case, other: str, data) -> bool:
    """Top-level equalities tie every key column to a column of `other`."""
    select = case.shape.select
    joins = select.args.get("joins") or []
    where = select.args.get("where")
    tied = set()
    for join in joins:
        if join.this.alias_or_name.lower() in (other, case.alias):
            tied.update(u.name.lower() for u in join.args.get("using") or [])
    for cond in [j.args.get("on") for j in joins] + [where and where.this]:
        for conj in _conjuncts(cond):
            if not isinstance(conj, exp.EQ):
                continue
            for a, b in ((conj.this, conj.expression),
                         (conj.expression, conj.this)):
                a, b = _unparen(a), _unparen(b)
                if isinstance(a, exp.Column) and isinstance(b, exp.Column) \
                        and _owner(a, case, data) == case.alias \
                        and _owner(b, case, data) == other:
                    tied.add(a.name.lower())
    return {k.lower() for k in case.key} <= tied


def _nullable(select) -> set[str]:
    """Aliases an outer join can fill with NULLs."""
    from_ = RC._arg(select, "from")
    seen = [from_.this.alias_or_name.lower()] if from_ is not None else []
    out: set[str] = set()
    for join in select.args.get("joins") or []:
        side = (join.args.get("side") or "").upper()
        alias = join.this.alias_or_name.lower()
        if side in ("RIGHT", "FULL"):
            out.update(seen)
        if side in ("LEFT", "FULL"):
            out.add(alias)
        seen.append(alias)
    return out


# -- reading the COUNTs ---------------------------------------------------------------
def _key_column(agg, case: Case, data):
    """The key column COUNT(u.id), or COUNT(CASE WHEN … THEN u.id END),
    counts; None for any other aggregate."""
    if not isinstance(agg, exp.Count):
        return None
    node = _unparen(agg.this)
    results, rest = [node], None
    if isinstance(node, exp.Case):
        results = [b.args.get("true") for b in node.args["ifs"]]
        rest = node.args.get("default")
    elif isinstance(node, exp.If):
        results, rest = [node.args.get("true")], node.args.get("false")
    if rest is not None and not isinstance(_unparen(rest), exp.Null):
        return None
    for col in map(_unparen, results):
        if not (isinstance(col, exp.Column)
                and _owner(col, case, data) == case.alias
                and col.name.lower() in {k.lower() for k in case.key}):
            return None
    return _unparen(results[0])


def _counted(case: Case) -> str:
    """What the COUNTs count, naming each as written. A condition is shown
    as `…`: it may compare with a value of a pii column."""
    names, some = [], []
    for agg in case.aggs:
        node = _unparen(agg.this)
        conditional = not isinstance(node, exp.Column)
        col = node if not conditional else next(
            c for c in RC._value_columns(node))
        text = f"CASE WHEN … THEN {col.sql()} END" if conditional else col.sql()
        text = f"COUNT({text})"
        if isinstance(agg.parent, exp.Filter):
            text, conditional = f"{text} FILTER (WHERE …)", True
        if text not in names:
            names.append(text)
        some.append(conditional)
    what = ("joined rows" if not any(some) else "some of the joined rows"
            if all(some) else "all or some of the joined rows")
    return (f"{' and '.join(names)} {'counts' if len(names) == 1 else 'count'} "
            f"{what}")


def _under_conditional_count(case: Case, data) -> bool:
    """COUNT(key) divides a conditional count. Nothing says whether the
    ratio is a share of the joined rows or of the table's rows, so it stays
    a finding, and its fix names both."""
    for agg in case.aggs:
        if _key_column(agg, case, data) is None:
            return False
    for agg in case.aggs:
        node = agg
        while isinstance(node.parent, (exp.Paren, exp.Cast, exp.Round,
                                       exp.Coalesce, exp.Nullif)):
            node = node.parent
        div = node.parent
        if isinstance(div, exp.Div) and div.expression is node and any(
                _is_conditional_count(a) for a in div.this.find_all(
                    exp.Sum, exp.Count, exp.CountIf)):
            return True
    return False


def _is_conditional_count(agg) -> bool:
    if isinstance(agg.this, exp.Distinct):
        return False   # distinct users over joined rows is no share of either
    if isinstance(agg, exp.CountIf):
        return True
    if isinstance(agg, exp.Sum) and RC._value_columns(agg.this):
        return False   # adds up a column
    return isinstance(agg.parent, exp.Filter) or (
        agg.this.find(exp.Case, exp.If, exp.Predicate) is not None)


def _owner(col, case: Case, data) -> str | None:
    """The alias a column belongs to; an unqualified one only when every
    table is in the catalog and one of them has it."""
    if col.table:
        return col.table.lower()
    hits = []
    for alias, (name, _) in case.shape.sources.items():
        columns = data.catalog.get((name or "").rpartition(".")[2].lower())
        if columns is None:
            return None
        if col.name.lower() in columns:
            hits.append(alias)
    return hits[0] if len(hits) == 1 else None


def _is_literal(node) -> bool:
    node = _unparen(node)
    while isinstance(node, (exp.Cast, exp.Neg)):
        node = _unparen(node.this)
    return isinstance(node, exp.Literal)
