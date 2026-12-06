"""`result/metric-reconciles` for `truequery verify --query`: with
`--metric <name>`, or with no flag when an aggregate output column is named
after a metric declared on a table the query reads (`resultcheck.auto_facts`).

Runs only when all of these hold, otherwise `not_applicable` with the reason:
1. `--metric <name>` names a metric in `metrics/*.yaml` (or the link above);
2. the query's GROUP BY is the metric's grain (the same columns), or both
   are ungrouped totals;
3. the query's WHERE is absent, or an AND of `=`, `IN`, `<`, `<=`, `>`,
   `>=` and `BETWEEN`, each a column of the metric's contract against
   literals only (an allowlist of AST node types).

When it applies, the governed metric is compiled by
`assertions.compile_metric_sql` (the metrics v1 compiler, which validates
the metric with `contract_v2`), the query's WHERE is added to it as the
slice, it runs read-only through the same Runner (gate, caps), and the
values are compared with `math.isclose(rel_tol=1e-6)`, or within half a
unit of the last place when the query ROUNDs to n places; a zero against
the metric's NULL (a total over no rows) is a match. Linked by name only,
a slice or group the metric counts no row of isn't compared.

What's kept: the finding's metrics hold counts and the largest relative
difference, never a value. The `why` of an ungrouped total names the two
numbers (the agent already sees the query's in the result table); a
grouped one gives counts only, never a group's key.
"""

from __future__ import annotations

import math
import unicodedata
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


def _same(a, b, tol: float | None = None) -> bool:
    """Equal; a zero against NULL (a total over no rows, which COALESCE or
    a CASE ... ELSE 0 turns into 0) is equal too. `tol`: the absolute
    tolerance of a query that ROUNDs to n places."""
    a, b = _number(a), _number(b)
    if a is None or b is None:
        return (a is None and b is None) or a == 0 or b == 0
    if tol is not None and isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= tol * (1 + 1e-9) or math.isclose(
            a, b, rel_tol=REL_TOL)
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


_AGG_NAMES = {"TOTAL"}  # SQLite's TOTAL(), which sqlglot leaves unparsed


def _is_agg(node) -> bool:
    return isinstance(node, exp.AggFunc) or (
        isinstance(node, exp.Anonymous) and str(node.name).upper() in _AGG_NAMES)


def _value_shape(node, kind: str):
    """(plain, round_places) for the expression holding the value. plain:
    an aggregate, maybe inside ROUND(x, n) and/or COALESCE/IFNULL(x, 0)
    (a ratio metric's value may also be a division), the shapes a link by
    name accepts. round_places: the n of a ROUND among those wrappers,
    for the comparison's tolerance in both modes."""
    if isinstance(node, exp.Alias):
        node = node.this
    places = None
    for _ in range(3):
        if isinstance(node, exp.Round):
            dec = node.args.get("decimals")
            if dec is None:
                places = 0
            elif isinstance(dec, exp.Literal) and not dec.is_string:
                try:
                    places = int(dec.this)
                except ValueError:
                    return False, None
            else:
                return False, None
            node = node.this
        elif isinstance(node, exp.Coalesce):
            rest = node.expressions or []
            if len(rest) != 1 or not (isinstance(rest[0], exp.Literal)
                                      and not rest[0].is_string
                                      and rest[0].this in ("0", "0.0")):
                return False, None
            node = node.this
        else:
            break
    if _is_agg(node):
        return True, places
    if kind == "ratio" and isinstance(node, exp.Div):
        return True, places
    return False, places


def applicability(sql: str, dialect: str, metric: dict, contract: dict | None,
                  auto: bool = False):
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
    value_node = tree.expressions[value_col]
    if not any(_is_agg(n) for n in value_node.walk()):
        return None, (f"the result column {names_out[value_col]} isn't an "
                      "aggregate, so there is no total to compare")
    plain, places = _value_shape(value_node, str(metric.get("kind") or ""))
    if auto and not plain:
        return None, (f"the result column {names_out[value_col]} has something "
                      "other than ROUND(…, n) or COALESCE(…, 0) around its "
                      "aggregate, so it isn't compared without --metric")
    grain_cols = []
    for g in grain:
        try:
            grain_cols.append(names_out.index(g.lower()))
        except ValueError:
            return None, (f"the grain column {g} isn't in the SELECT list")
    return {"relation": relation, "grain": grain, "grain_cols": grain_cols,
            "slice": slice_, "value_col": value_col,
            "round": places,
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


def _fold(text: str) -> str:
    """Text as MySQL's default collation (utf8mb4_0900_ai_ci) compares it:
    without case or accents."""
    return "".join(c for c in unicodedata.normalize("NFKD", text)
                   if not unicodedata.combining(c)).casefold()


def _group_maps(mine_rows, their_rows, dialect: str):
    """{group key: value} for the query's groups and the metric's. A key is
    the group's values as text. On MySQL the server compares text by the
    column's collation, by default without case or accents, so 'Paid' and
    'paid' are one group and either can stand for it: when folding case and
    accents merges no two groups on either side, the groups are matched
    that way, as the server would. If it would merge two, the server kept
    them apart (a case-sensitive collation) and the keys stay exact."""
    def exact(vals):
        return tuple(str(_number(v)) for v in vals)

    def folded(vals):
        return tuple(_fold(v) if isinstance(v, str) else str(_number(v))
                     for v in vals)

    mine = {exact(k): v for k, v in mine_rows}
    theirs = {exact(k): v for k, v in their_rows}
    if dialect == "mysql":
        f_mine = {folded(k): v for k, v in mine_rows}
        f_theirs = {folded(k): v for k, v in their_rows}
        if len(f_mine) == len(mine) and len(f_theirs) == len(theirs):
            return f_mine, f_theirs
    return mine, theirs


def check_metric(runner, sql: str, result, *, name: str, metric: dict | None,
                 contract: dict | None, target: str, connection: str,
                 auto: bool = False):
    if metric is None:
        return _finding("not_applicable", f"no metric named {name} in metrics/",
                        target, connection)
    plan, why = applicability(sql, runner.dialect, metric, contract, auto=auto)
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
    tol = None if plan.get("round") is None else 0.5 * 10 ** -plan["round"]
    if not gc:
        got = result.rows[0][vc] if result.rows else None
        want = res.rows[0][-1] if res.rows else None
        diff = _rel_diff(got, want)
        metrics = {"metric": name, "groups": 1, "groups_differ": 0,
                   "max_rel_diff": diff}
        if auto and want is None and got is not None:
            return _finding("not_applicable", f"{name} counts no row in this "
                            "slice (its filter excludes them all), so there is "
                            "nothing to compare", target, connection,
                            metrics={"metric": name})
        if _same(got, want, tol):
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
                "filter), or check the join and filters that change it, or give "
                "the column another name if it's a different measure; ask the "
                "user if the query means something else", metrics=metrics)
    mine, theirs = _group_maps(
        [([r[i] for i in gc], r[vc]) for r in result.rows],
        [(list(r[:len(gc)]), r[-1]) for r in res.rows], runner.dialect)
    keys = set(mine) | set(theirs)
    left_out = 0
    if auto:
        # Linked by name only: a group the metric counts no row of isn't
        # compared (the same rule as for a total).
        kept = {k for k in keys
                if not (theirs.get(k) is None and mine.get(k) is not None)}
        left_out, keys = len(keys) - len(kept), kept
        if not keys:
            return _finding("not_applicable", f"{name} counts no row in this "
                            "slice (its filter excludes them all), so there is "
                            "nothing to compare", target, connection,
                            metrics={"metric": name})
    differ = [k for k in keys if not _same(mine.get(k), theirs.get(k), tol)]
    diffs = [d for k in keys if k in mine and k in theirs
             if (d := _rel_diff(mine[k], theirs[k])) is not None]
    metrics = {"metric": name, "groups": len(keys), "groups_differ": len(differ),
               "only_in_query": sum(1 for k in keys if k not in theirs),
               "only_in_metric": sum(1 for k in keys if k not in mine),
               "max_rel_diff": max(diffs) if diffs else None}
    per = ", ".join(plan["grain"])
    metrics["left_out"] = left_out
    skipped = (f"; {left_out:,} group{'' if left_out == 1 else 's'} it counts "
               "no row of left out" if left_out else "")
    if not differ:
        return _finding("pass", f"{name} matches metrics/ in all "
                        f"{len(keys):,} groups ({per}){skipped}", target,
                        connection, metrics=metrics)
    return _finding(
        "fail", f"{len(differ):,} of {len(keys):,} groups ({per}) differ from "
        f"{name} as metrics/ defines it for the same slice{skipped}",
        target, connection,
        fix=f"compute {name} as metrics/ defines it (the aggregate and its "
            "filter), or give the column another name if it's a different "
            "measure; ask the user if the query means something else",
        metrics=metrics)
