"""`result/metric-reconciles` for `truequery verify --query … --metric <name>`.

Runs only when all three hold, otherwise `not_applicable` with the reason:
1. `--metric <name>` names a metric in `metrics/*.yaml`;
2. the query's GROUP BY is the metric's grain (the same columns), or both
   are ungrouped totals;
3. the query's WHERE is absent, or an AND of `=`, `IN`, `<`, `<=`, `>`,
   `>=` and `BETWEEN`, each a column of the metric's contract against
   literals only (an allowlist of AST node types).

When it applies, the governed metric is compiled by
`assertions.compile_metric_sql` (the metrics v1 compiler, which validates
the metric with `contract_v2`), the query's WHERE is added to it as the
slice, it runs read-only through the same Runner (gate, caps), and the
values are compared with `math.isclose(rel_tol=1e-6)`.

What's kept: the finding's metrics hold counts and the largest relative
difference, never a value. The `why` of an ungrouped total names the two
numbers (the agent already sees the query's in the result table); a
grouped one gives counts only, never a group's key.
"""

from __future__ import annotations

import math
from decimal import Decimal

import sqlglot
from sqlglot import exp

RULE = "result/metric-reconciles"
REL_TOL = 1e-6
# The WHERE allowlist: exact node types (subclasses don't count).
_SLICE_PREDICATES = (exp.EQ, exp.In, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between)
_SLICE_NODES = frozenset({*_SLICE_PREDICATES, exp.And, exp.Paren, exp.Column,
                          exp.Identifier, exp.Literal, exp.Neg, exp.Boolean,
                          exp.Null})


def _finding(status, why, target, connection, fix="", metrics=None):
    from truequery.resultcheck import ResultFinding
    return ResultFinding(RULE, "warning", status, target, connection, why, fix,
                         metrics or {})


def _conjuncts(node):
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [node]


def _number(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    return value  # not a number: compared as is


def _same(a, b) -> bool:
    a, b = _number(a), _number(b)
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=REL_TOL)
    return a == b


def _rel_diff(a, b) -> float | None:
    a, b = _number(a), _number(b)
    if not isinstance(a, float) or not isinstance(b, float):
        return None
    scale = max(abs(a), abs(b))
    return 0.0 if scale == 0 else abs(a - b) / scale


def _text(value) -> str:
    value = _number(value)
    if value is None:
        return "NULL"
    if isinstance(value, float):
        return f"{value:,.6f}".rstrip("0").rstrip(".") if abs(value) < 1e15 \
            else f"{value:.6g}"
    return str(value)


def applicability(sql: str, dialect: str, metric: dict, contract: dict | None):
    """(plan, None) when the check applies, else (None, reason).
    plan: {relation, alias, grain, slice: [conditions], value_col}."""
    from truequery import assertions as A
    if contract is None:
        return None, (f"no contract for the metric's dataset "
                      f"{metric.get('dataset')}, so its columns aren't known")
    columns = {str(c) for c in (contract.get("columns") or {})}
    lower = {c.lower(): c for c in columns}
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001
        return None, "the query couldn't be parsed"
    while isinstance(tree, exp.Subquery):
        tree = tree.this
    if not isinstance(tree, exp.Select):
        return None, "it isn't a plain SELECT"
    for arg, why in (("with", "it has a CTE"), ("with_", "it has a CTE"),
                     ("having", "it has a HAVING"), ("limit", "it has a LIMIT"),
                     ("distinct", "it is SELECT DISTINCT"),
                     ("qualify", "it has a QUALIFY")):
        if tree.args.get(arg) is not None:
            return None, why
    if any(p.find(exp.Window) for p in tree.expressions):
        return None, "it uses window functions"
    from_ = tree.args.get("from") or tree.args.get("from_")
    joins = tree.args.get("joins") or []
    names = {str(metric.get("dataset") or "").lower(),
             str(contract.get("table") or "").lower(),
             str(contract.get("dataset") or "").lower()} - {""}
    sources = ([from_.this] if from_ is not None else []) + [j.this for j in joins]
    matching = [t for t in sources if isinstance(t, exp.Table) and (
        t.name.lower() in names or f"{t.db}.{t.name}".lower() in names)]
    if len(matching) != 1:
        return None, (f"it doesn't read {metric.get('dataset')} (the metric's "
                      "dataset) once, as a table" if not matching else
                      f"it reads {metric.get('dataset')} more than once")
    source = matching[0]
    alias = source.alias_or_name.lower()
    relation = ".".join(p for p in (source.catalog, source.db, source.name) if p)

    def own_column(col) -> str | None:
        if not isinstance(col, exp.Column):
            return None
        if col.table and col.table.lower() not in (alias, source.name.lower()):
            return None
        if not col.table and joins:
            return None  # with a join, an unqualified column could be either
        return lower.get(col.name.lower())

    # 2. GROUP BY against the metric's grain.
    try:
        grain = A._grain_columns_from_metric(metric.get("grain"),
                                             allowed_columns=columns)
    except ValueError as exc:
        return None, f"the metric's grain can't be read ({exc})"
    group = tree.args.get("group")
    by_alias = {p.alias.lower(): p.this for p in tree.expressions
                if isinstance(p, exp.Alias)}
    grouped = []
    for g in (group.expressions if group is not None else []):
        if isinstance(g, exp.Literal) and g.is_int:
            idx = int(g.this) - 1
            if not 0 <= idx < len(tree.expressions):
                return None, "a GROUP BY position is outside the SELECT list"
            g = tree.expressions[idx]
            g = g.this if isinstance(g, exp.Alias) else g
        elif isinstance(g, exp.Column) and not g.table and g.name.lower() in by_alias \
                and g.name.lower() not in lower:
            g = by_alias[g.name.lower()]
        name = own_column(g)
        if name is None:
            return None, (f"its GROUP BY has {g.sql(dialect=dialect)}, which "
                          "isn't a column of the metric's dataset")
        grouped.append(name)
    if {g.lower() for g in grouped} != {g.lower() for g in grain}:
        want = ", ".join(grain) or "none (a total)"
        got = ", ".join(grouped) or "none (a total)"
        return None, (f"its GROUP BY ({got}) isn't the metric's grain ({want})")
    # 3. WHERE: an AND of allowed predicates on contract columns, literals only.
    slice_ = []
    where = tree.args.get("where")
    if where is not None:
        for node in where.this.walk():
            if type(node) not in _SLICE_NODES:
                return None, (f"its WHERE has {type(node).key.upper()}; only an AND "
                              "of =, IN, <, <=, >, >= and BETWEEN on the "
                              "dataset's columns compares")
        for cond in _conjuncts(where.this):
            if type(cond) not in _SLICE_PREDICATES:
                return None, ("its WHERE isn't an AND of =, IN, <, <=, >, >= "
                              "and BETWEEN")
            cols = list(cond.find_all(exp.Column))
            subject = cond.this
            if own_column(subject) is None:
                return None, (f"its WHERE tests {subject.sql(dialect=dialect)}, "
                              "which isn't a column of the metric's contract"
                              + (" (qualify it with the table's alias)"
                                 if joins and isinstance(subject, exp.Column)
                                 and not subject.table else ""))
            if len(cols) != 1:
                return None, ("its WHERE compares a column with another column; "
                              "only literals compare")
            if isinstance(cond, exp.In) and (cond.args.get("query") is not None
                                             or cond.args.get("field") is not None):
                return None, "its WHERE has IN over a subquery"
            c = cond.copy()
            for col in c.find_all(exp.Column):
                col.replace(exp.column(own_column(col), quoted=True))
            slice_.append(c)
    # The column holding the metric's value.
    names_out = [p.alias_or_name.lower() for p in tree.expressions]
    mname = str(metric.get("metric") or "").lower()
    grain_lower = {g.lower() for g in grain}
    rest = [i for i, n in enumerate(names_out) if n not in grain_lower]
    if mname in names_out:
        value_col = names_out.index(mname)
    elif len(rest) == 1:
        value_col = rest[0]
    else:
        return None, (f"no result column is named {metric.get('metric')}, so the "
                      "value to compare isn't known (alias it AS "
                      f"{metric.get('metric')})")
    if not tree.expressions[value_col].find(exp.AggFunc):
        return None, (f"the result column {names_out[value_col]} isn't an "
                      "aggregate, so there is no total to compare")
    grain_cols = []
    for g in grain:
        try:
            grain_cols.append(names_out.index(g.lower()))
        except ValueError:
            return None, (f"the grain column {g} isn't in the SELECT list")
    return {"relation": relation, "grain": grain, "grain_cols": grain_cols,
            "slice": slice_, "value_col": value_col,
            "columns": columns}, None


def compile_sliced(metric: dict, plan: dict, dialect: str) -> str:
    from truequery import assertions as A
    sql = A.compile_metric_sql(metric, dialect, relation=plan["relation"],
                               allowed_columns=plan["columns"])
    tree = sqlglot.parse_one(sql, read=dialect)
    if plan["slice"]:
        cond = plan["slice"][0].copy()
        for more in plan["slice"][1:]:
            cond = exp.and_(cond, more.copy())
        tree = tree.where(cond)
    return tree.sql(dialect=dialect)


def check_metric(runner, sql: str, result, *, name: str, metric: dict | None,
                 contract: dict | None, target: str, connection: str):
    if metric is None:
        return _finding("not_applicable", f"no metric named {name} in metrics/",
                        target, connection)
    plan, why = applicability(sql, runner.dialect, metric, contract)
    if plan is None:
        return _finding("not_applicable", why, target, connection,
                        metrics={"metric": name})
    if result.truncated:
        return _finding("not_verified", "the result was cut at max_rows, so "
                        "not every group could be compared", target, connection,
                        metrics={"metric": name})
    try:
        governed_sql = compile_sliced(metric, plan, runner.dialect)
    except ValueError as exc:
        return _finding("not_applicable", f"the metric can't be compiled ({exc})",
                        target, connection, metrics={"metric": name})
    res, why = runner.run(governed_sql, f"{RULE} {name}")
    if res is None:
        return _finding("not_verified", why, target, connection,
                        metrics={"metric": name})
    vc, gc = plan["value_col"], plan["grain_cols"]
    if not gc:
        got = result.rows[0][vc] if result.rows else None
        want = res.rows[0][-1] if res.rows else None
        diff = _rel_diff(got, want)
        metrics = {"metric": name, "groups": 1, "groups_differ": 0,
                   "max_rel_diff": diff}
        if _same(got, want):
            return _finding("pass", f"{name} matches metrics/", target,
                            connection, metrics=metrics)
        metrics["groups_differ"] = 1
        theirs_text = (_text(want) if want is not None else
                       "nothing (no row in this slice is one it counts)")
        return _finding(
            "fail", f"the query gives {_text(got)}, but {name} as metrics/ "
            f"defines it gives {theirs_text} for the same slice",
            target, connection,
            fix=f"compute {name} as metrics/ defines it (the aggregate and its "
                "filter), or check the join and filters that change it; ask the "
                "user if the query means something else", metrics=metrics)
    norm = lambda row: tuple(  # noqa: E731
        str(_number(row[i])) for i in gc)
    mine = {norm(r): r[vc] for r in result.rows}
    theirs = {tuple(str(_number(v)) for v in r[:len(gc)]): r[-1] for r in res.rows}
    keys = set(mine) | set(theirs)
    differ = [k for k in keys if k not in mine or k not in theirs
              or not _same(mine[k], theirs[k])]
    diffs = [d for k in keys if k in mine and k in theirs
             if (d := _rel_diff(mine[k], theirs[k])) is not None]
    metrics = {"metric": name, "groups": len(keys), "groups_differ": len(differ),
               "only_in_query": sum(1 for k in keys if k not in theirs),
               "only_in_metric": sum(1 for k in keys if k not in mine),
               "max_rel_diff": max(diffs) if diffs else None}
    per = ", ".join(plan["grain"])
    if not differ:
        return _finding("pass", f"{name} matches metrics/ in all "
                        f"{len(keys):,} groups ({per})", target, connection,
                        metrics=metrics)
    return _finding(
        "fail", f"{len(differ):,} of {len(keys):,} groups ({per}) differ from "
        f"{name} as metrics/ defines it for the same slice",
        target, connection,
        fix=f"compute {name} as metrics/ defines it (the aggregate and its "
            "filter); ask the user if the query means something else",
        metrics=metrics)
