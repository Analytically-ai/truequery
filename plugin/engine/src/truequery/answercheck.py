"""Answer checks for `truequery verify --query` (0.3.1).

An agent that runs `verify --query` is almost always answering a question.
The classic mechanical wrong answers are a filter value that never occurs
(`gender = 'Female'` when the column holds 'F') and a column that is never
filled. Both show in the data, read-only:

- `filter_diagnosis`: when a query returns nothing (or a total covers no
  rows), run each top-level AND condition of the WHERE on its own table and
  name the first one that matches 0 rows;
- `result/value-not-in-column`: a base-table column compared with a string
  literal (`=`, `IN`, `LIKE`) that no row holds, even when the query
  returned rows;
- `result/null-input-column`: a base-table column the query filters, joins,
  groups, sorts or aggregates on that is NULL in every row.

Every extra query is built from the parsed query with sqlglot (identifiers
and literals copied as nodes, never pasted text) and runs through
`resultcheck.Runner`, so the read-only gate, the row cap, the time cap and
Postgres's read-only transaction all apply. Values from the data appear
only in a finding's `display` lines, which `verify --query` prints to
stdout (and into `--json` only with `--rows`); never in `why`, `metrics`,
the evidence log, the session or the receipt.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

VALUE = "result/value-not-in-column"
NULL_INPUT = "result/null-input-column"
MAX_LITERALS = 8          # string literals checked per query
MAX_COLUMNS = 10          # input columns checked per query
MAX_CONDITIONS = 8        # WHERE conditions tried when a query is empty
TOP_VALUES = 10           # the column's most common values shown on stdout
STRING_TYPES = {"string"}


@dataclass
class ColRef:
    label: str                  # the table as the query names it
    table: exp.Table            # the FROM/JOIN node (alias included)
    ident: exp.Identifier       # the column as the query spelled it

    @property
    def key(self) -> tuple[str, str]:
        return (self.label.lower(), self.ident.name.lower())


@dataclass
class Plan:
    """What the query compares and reads, resolved to base-table columns."""
    ok: bool = True
    why: str = ""
    literals: list = field(default_factory=list)  # (ColRef, op, exp.Literal)
    # Where each literal (ref.key, op, value) occurs: the IN lists it is one
    # of the alternatives in (a frozenset of the list's literal keys each),
    # and whether it also occurs on its own (=, LIKE, or a one-value IN).
    in_lists: dict = field(default_factory=dict)  # key -> [frozenset(keys)]
    alone: set = field(default_factory=set)       # keys compared on their own
    unresolved_literals: int = 0
    inputs: dict = field(default_factory=dict)    # key -> (ColRef, set(roles))
    root_scope: object = None
    catalog: dict = field(default_factory=dict)


# -- reading the query ------------------------------------------------------------
def _tables_of(scope) -> dict:
    return {name: src for name, src in scope.sources.items()
            if isinstance(src, exp.Table)}


def _bare(label: str) -> str:
    return label.rpartition(".")[2].lower()


def _projection_aliases(scope) -> set[str]:
    node = scope.expression
    if not isinstance(node, exp.Select):
        return set()
    return {p.alias.lower() for p in node.expressions
            if isinstance(p, exp.Alias) and p.alias}


def resolve(col: exp.Column, scope, catalog: dict) -> ColRef | None:
    """The base-table column `col` reads in `scope`, or None when it is a
    CTE's or subquery's column, an alias, or can't be told apart."""
    from truequery.resultcheck import table_label
    if not isinstance(col.this, exp.Identifier):
        return None
    tables = _tables_of(scope)
    name = col.name.lower()
    if col.table:
        src = scope.sources.get(col.table)
        if src is None:
            src = next((s for k, s in scope.sources.items()
                        if k.lower() == col.table.lower()), None)
        if not isinstance(src, exp.Table):
            return None
        cols = catalog.get(_bare(table_label(src)))
        if cols is not None and name not in cols:
            return None
        return ColRef(table_label(src), src, col.this)
    if name in _projection_aliases(scope):
        return None
    if len(scope.sources) == 1 and len(tables) == 1:
        src = next(iter(tables.values()))
        cols = catalog.get(_bare(table_label(src)))
        if cols is not None and name not in cols:
            return None
        return ColRef(table_label(src), src, col.this)
    if len(tables) != len(scope.sources):
        return None   # a CTE or subquery may hold the column too
    hits = []
    for src in tables.values():
        cols = catalog.get(_bare(table_label(src)))
        if cols is None:
            return None
        if name in cols:
            hits.append(src)
    if len(hits) != 1:
        return None
    return ColRef(table_label(hits[0]), hits[0], col.this)


def _string(node) -> bool:
    return isinstance(node, exp.Literal) and node.is_string


def _in_scope(clause):
    from sqlglot.optimizer.scope import walk_in_scope
    return walk_in_scope(clause) if clause is not None else ()


def plan_query(sql: str, dialect: str, catalog: dict) -> Plan:
    from sqlglot.optimizer.scope import traverse_scope, walk_in_scope
    plan = Plan(catalog=catalog)
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
        scopes = traverse_scope(tree)
    except Exception:  # noqa: BLE001 - unreadable: say so, never crash
        plan.ok, plan.why = False, "the query couldn't be read for these checks"
        return plan
    if not scopes:
        plan.ok, plan.why = False, "the query has no SELECT to read"
        return plan
    plan.root_scope = scopes[-1]

    def add_input(col, scope, role):
        ref = resolve(col, scope, catalog)
        if ref is None:
            return
        _, roles = plan.inputs.setdefault(ref.key, (ref, set()))
        roles.add(role)

    for scope in scopes:
        node = scope.expression
        for n in walk_in_scope(node):
            pairs = []
            parent = n.parent
            while isinstance(parent, exp.Paren):
                parent = parent.parent
            if isinstance(parent, exp.Not) or n.args.get("negate"):
                pass   # NOT IN ('x'), NOT LIKE: a value no row holds is harmless
            elif isinstance(n, exp.EQ):
                if isinstance(n.this, exp.Column) and _string(n.expression):
                    pairs.append((n.this, "=", n.expression))
                elif isinstance(n.expression, exp.Column) and _string(n.this):
                    pairs.append((n.expression, "=", n.this))
            elif isinstance(n, exp.In) and isinstance(n.this, exp.Column) \
                    and not n.args.get("query"):
                pairs += [(n.this, "=", e) for e in n.expressions if _string(e)]
            elif isinstance(n, (exp.Like, exp.ILike)) \
                    and not isinstance(n.parent, exp.Escape) \
                    and isinstance(n.this, exp.Column) and _string(n.expression):
                pairs.append((n.this, "ILIKE" if isinstance(n, exp.ILike)
                              else "LIKE", n.expression))
            resolved = []
            for col, op, lit in pairs:
                ref = resolve(col, scope, catalog)
                if ref is None:
                    plan.unresolved_literals += 1
                else:
                    plan.literals.append((ref, op, lit))
                    resolved.append((ref.key, op, lit.this))
            group = frozenset(resolved)
            if isinstance(n, exp.In) and len(group) > 1:
                for key in resolved:
                    plan.in_lists.setdefault(key, []).append(group)
            else:
                plan.alone.update(resolved)
            if isinstance(n, exp.AggFunc):
                for col in n.find_all(exp.Column):
                    add_input(col, scope, "aggregate")
        if not isinstance(node, exp.Select):
            continue
        where = node.args.get("where")
        for n in _in_scope(where):
            if isinstance(n, exp.Column):
                add_input(n, scope, _where_role(n))
        if scope is plan.root_scope:
            # A top-level AND condition on the column that is never true
            # when it is NULL: then no row survives, whatever else applies.
            for cond in _conjuncts(where):
                negated = isinstance(cond, exp.Not)
                inner = _unparen(cond.this) if negated else cond
                if negated and _is_null_test(inner):
                    add_input(_unparen(inner.this), scope, "drops_not_null")
                    add_input(_unparen(inner.this), scope, "drops_all")
                elif not negated and isinstance(cond, _DROPS_NULL) \
                        and isinstance(_unparen(cond.this), exp.Column):
                    add_input(_unparen(cond.this), scope, "drops_all")
        for n in _in_scope(node.args.get("having")):
            if isinstance(n, exp.Column):
                add_input(n, scope, "filter")
        for j in node.args.get("joins") or []:
            for n in _in_scope(j.args.get("on")):
                if isinstance(n, exp.Column):
                    add_input(n, scope, "join")
        for n in _in_scope(node.args.get("group")):
            if isinstance(n, exp.Column):
                add_input(n, scope, "group")
        for n in _in_scope(node.args.get("order")):
            if isinstance(n, exp.Column):
                add_input(n, scope, "sort")
    return plan


def catalog_for(adapter, labels) -> dict:
    """{bare table name: {column (lowercase): logical type}} from the
    catalog, for the tables the query reads. A table the catalog doesn't
    list (a view on some engines) is simply absent."""
    bare = sorted({_bare(label) for label in labels})
    if not bare:
        return {}
    try:
        metas = adapter.introspect_schema(tables=bare)
    except Exception:  # noqa: BLE001 - no catalog: resolve without it
        return {}
    out: dict = {}
    for meta in metas:
        name = meta.relation.rpartition(".")[2].lower()
        if name in bare:
            cols = out.setdefault(name, {})
            for c in meta.columns:
                cols.setdefault(c.name.lower(), c.logical_type)
    return out


# -- building our own queries -------------------------------------------------------
def _table(ref: ColRef) -> exp.Table:
    return ref.table.copy()


def _col(ref: ColRef) -> exp.Column:
    """The column, qualified the way the query's FROM names its table."""
    alias = ref.table.args.get("alias")
    qual = (alias.this.copy() if alias is not None and alias.this is not None
            else ref.table.this.copy())
    return exp.Column(this=ref.ident.copy(), table=qual)


def _exists_sql(ref: ColRef, cond: exp.Expression, dialect: str) -> str:
    return (exp.select(exp.Literal.number(1)).from_(_table(ref))
            .where(cond).limit(1).sql(dialect=dialect))


def _compare(ref: ColRef, op: str, lit: exp.Literal, lower: bool) -> exp.Expression:
    left: exp.Expression = _col(ref)
    right: exp.Expression = lit.copy()
    if lower:
        left, right = exp.Lower(this=left), exp.Lower(this=right)
    if op == "=":
        return exp.EQ(this=left, expression=right)
    if op == "ILIKE":
        return exp.ILike(this=left, expression=right)
    return exp.Like(this=left, expression=right)


def _count_sql(ref: ColRef, dialect: str) -> str:
    return (exp.select(exp.Count(this=exp.Star())).from_(_table(ref))
            .sql(dialect=dialect))


def _show(value) -> str:
    from truequery.resultcheck import _cell
    if isinstance(value, str):
        return "'" + _cell(value).replace("'", "''") + "'"
    return _cell(value)


def _lit_text(lit: exp.Literal) -> str:
    from truequery.resultcheck import _cell
    return "'" + _cell(lit.this).replace("'", "''") + "'"


# -- the checks ---------------------------------------------------------------------
def _pii_why(names) -> str:
    return getattr(names, "why", "") or "a contract marks it pii"


def check_values(plan: Plan, runner, pii, target, connection, catalog,
                 quiet_alternatives: bool = True) -> list:
    """`result/value-not-in-column`. `pii(label)` gives the lowercase pii
    column names for a table. With `quiet_alternatives` (the query returned
    rows), a value no row holds that is one of several in an IN list where
    another value occurs isn't a finding; it is named on screen only."""
    from truequery.resultcheck import ResultFinding, _n

    def finding(status, why, fix="", metrics=None, display=()):
        return ResultFinding(VALUE, "warning", status, target, connection, why,
                             fix, metrics or {}, tuple(display))
    if not plan.ok:
        return [finding("not_verified", plan.why)]
    seen, todo = set(), []
    for ref, op, lit in plan.literals:
        types = catalog.get(_bare(ref.label))
        logical = (types or {}).get(ref.ident.name.lower())
        if logical is not None and logical not in STRING_TYPES:
            continue   # a date or number compared with text: not a value check
        k = (ref.key, op, lit.this)
        if k not in seen:
            seen.add(k)
            todo.append((ref, op, lit))
    if not todo:
        why = "no comparison of a table's column with a string literal"
        if plan.unresolved_literals:
            why += (f" ({plan.unresolved_literals} on a CTE's, subquery's or "
                    "unqualified column not checked)")
        return [finding("not_applicable", why)]
    out, checked, skipped, reason = [], 0, max(0, len(todo) - MAX_LITERALS), None
    shown_cols: set = set()
    found: dict = {}   # (ref.key, op, value) -> True (a row holds it) / False
    missing = []
    for ref, op, lit in todo[:MAX_LITERALS]:
        res, reason_now = runner.run(
            _exists_sql(ref, _compare(ref, op, lit, False), runner.dialect),
            f"{VALUE} on {ref.label}")
        if res is None:
            reason = reason or reason_now
            skipped += 1
            continue
        checked += 1
        found[(ref.key, op, lit.this)] = bool(res.row_count)
        if not res.row_count:
            missing.append((ref, op, lit))
    listed: list[str] = []   # on screen only (never a pii column's value)
    for ref, op, lit in missing:
        key = (ref.key, op, lit.this)
        if quiet_alternatives \
                and _another_listed_value_matches(plan, key, found) \
                and not _case_variant_outside_lists(plan, ref, op, lit, key,
                                                    runner):
            # One of several alternatives in an IN list: not a wrong filter.
            col = ref.ident.name
            listed.append(
                f"{ref.label}.{col}: {_lit_text(lit)} isn't in any row; "
                "another value in its IN list is"
                if col.lower() not in pii(ref.label) else
                f"{ref.label}.{col}: one IN-list value isn't in any row; "
                f"another value in its list is ({_pii_why(pii(ref.label))})")
            continue
        col = ref.ident.name
        is_pii = col.lower() in pii(ref.label)
        cond = (f"{col} {op} {_lit_text(lit)}" if not is_pii
                else f"{col} {op} the literal in the query")
        metrics = {"table": ref.label, "column": col, "operator": op,
                   "case_only": False, "pii": is_pii}
        why = f"no row in {ref.label} has {cond}"
        fix = (f"use a value {col} actually holds (look at its values), or, "
               "if none is right, say the answer is zero or empty to the user")
        display: list[str] = []
        ci, why_ci = runner.run(
            (exp.select(_col(ref)).from_(_table(ref))
             .where(_compare(ref, op, lit, True)).limit(1)
             .sql(dialect=runner.dialect)), f"{VALUE} on {ref.label}")
        if ci is None:   # the reason holds no value from the data
            metrics["case_only"] = None
            why += f"; a match that differs only in case was not checked ({why_ci})"
        elif ci.row_count:
            metrics["case_only"] = True
            why += ("; a value that differs only in case exists, and the "
                    "comparison is case-sensitive")
            fix = (f"match the case the data uses, or compare LOWER({col}) "
                   "with a lowercase literal")
            if not is_pii:
                display.append(f"{_show(ci.rows[0][0])} exists in "
                               f"{ref.label}.{col}; the comparison is "
                               "case-sensitive")
        if is_pii:
            display.append(f"values in {ref.label}.{col}: not shown "
                           f"({_pii_why(pii(ref.label))})")
        elif ref.key not in shown_cols:
            shown_cols.add(ref.key)
            c = _col(ref)
            top = (exp.select(c.copy(), exp.Count(this=exp.Star()))
                   .from_(_table(ref)).where(exp.Not(this=exp.Is(
                       this=c.copy(), expression=exp.Null())))
                   .group_by(c.copy())
                   .order_by(exp.Ordered(this=exp.Literal.number(2), desc=True),
                             exp.Literal.number(1))
                   .limit(TOP_VALUES).sql(dialect=runner.dialect))
            vals, why_vals = runner.run(top, f"{VALUE} values on {ref.label}")
            if vals is None:
                display.append(f"values in {ref.label}.{col}: not shown: "
                               f"{why_vals}")
            else:
                text = " · ".join(f"{_show(v)} {_n(int(n))}"
                                  for v, n in vals.rows)
                more = " (most common first)" if len(vals.rows) == TOP_VALUES else ""
                display.append(f"values in {ref.label}.{col}{more}: "
                               + (text or "none (NULL in every row)"))
        out.append(finding("fail", why, fix, metrics, display))
    if skipped:
        why = (f"{_n(skipped)} of {_n(len(todo))} string comparisons not checked: "
               + (reason or f"at most {MAX_LITERALS} are checked per query"))
        out.append(finding("not_verified", why,
                           metrics={"checked": checked, "not_checked": skipped}))
    if not any(f.status == "fail" for f in out) and checked:
        why = f"every string literal found in its column ({_n(checked)} checked)"
        if listed:
            why = (f"every string literal found in its column, or listed in "
                   f"an IN list beside one that was ({_n(checked)} checked)")
        out.append(finding("pass", why,
                           metrics={"checked": checked,
                                    "in_list_alternatives": len(listed)},
                           display=listed))
    return out


def _case_variant_outside_lists(plan: Plan, ref, op, lit, key, runner) -> bool:
    """True when the column holds `lit` in another case that none of its IN
    lists names (`IN ('Refunded', 'cancelled')` over 'refunded': the
    refunded rows are silently left out). Unknown (a cap) counts as True:
    then the literal is reported as before."""
    values = sorted({k[2] for group in plan.in_lists.get(key, ())
                     for k in group})
    cond = exp.and_(_compare(ref, op, lit, True), exp.Not(this=exp.In(
        this=_col(ref), expressions=[exp.Literal.string(v) for v in values])))
    res, _ = runner.run(_exists_sql(ref, cond, runner.dialect),
                        f"{VALUE} on {ref.label}")
    return res is None or bool(res.row_count)


def _another_listed_value_matches(plan: Plan, key, found: dict) -> bool:
    """True when `key` (a literal no row holds) appears only as one of the
    alternatives of IN lists, and in each of them another value does
    occur: `status IN ('paid', 'Paid')` is a defensive list, not a wrong
    filter. A literal also compared on its own, or in a list where no
    other value was found (or checked), still counts."""
    lists = plan.in_lists.get(key)
    if not lists or key in plan.alone:
        return False
    return all(any(found.get(other) for other in group if other != key)
               for group in lists)


_EFFECTS = {
    "sort": "ORDER BY {c} picks an arbitrary row",
    "filter_not_null": "{c} IS NOT NULL is never true",
    "filter_null": "{c} IS NULL is true for every row",
    "filter": "a filter on {c} sees only NULLs",
    "join": "a join on {c} matches no row",
    "group": "GROUP BY {c} puts every row in one NULL group",
    "aggregate": "aggregates over {c} are NULL (COUNT({c}) is 0)",
}


def check_null_inputs(plan: Plan, runner, target, connection,
                      nothing: bool | None = None) -> list:
    """`result/null-input-column`. `nothing`: whether the query returned
    no rows (or a total over none); "drops every row" is said only then."""
    from truequery.resultcheck import ResultFinding, _n, _rows

    def finding(status, why, fix="", metrics=None):
        return ResultFinding(NULL_INPUT, "warning", status, target, connection,
                             why, fix, metrics or {})
    if not plan.ok:
        return [finding("not_verified", plan.why)]
    inputs = list(plan.inputs.values())
    if not inputs:
        return [finding("not_applicable", "the query filters, joins, groups, "
                        "sorts or aggregates on no base-table column")]
    out, checked, skipped, reason = [], 0, max(0, len(inputs) - MAX_COLUMNS), None
    counts: dict = {}
    for ref, roles in inputs[:MAX_COLUMNS]:
        cond = exp.Not(this=exp.Is(this=_col(ref), expression=exp.Null()))
        res, why_not = runner.run(_exists_sql(ref, cond, runner.dialect),
                                  f"{NULL_INPUT} on {ref.label}")
        if res is None:
            reason, skipped = reason or why_not, skipped + 1
            continue
        checked += 1
        if res.row_count:
            continue
        if ref.label.lower() not in counts:
            cnt, why_not = runner.run(_count_sql(ref, runner.dialect),
                                      f"{NULL_INPUT} on {ref.label}")
            counts[ref.label.lower()] = ((None, why_not) if cnt is None
                                         else (int(cnt.rows[0][0] or 0), None))
        n, why_count = counts[ref.label.lower()]
        if n == 0:
            continue   # an empty table: the empty-result check's business
        if n is None:
            # no non-NULL value, but the table may be empty: not a finding
            reason, skipped = reason or why_count, skipped + 1
            checked -= 1
            continue
        col = ref.ident.name
        order = ["filter_not_null", "sort", "filter_null", "filter", "join",
                 "group", "aggregate"]
        if "drops_all" in roles and nothing is not False:
            # The WHERE leaves no row: sorting, grouping or adding up
            # what's left doesn't arise.
            effects = [("WHERE {c} IS NOT NULL drops every row"
                        if "drops_not_null" in roles else
                        "a WHERE condition on {c} drops every row").format(c=col)]
        else:
            effects = [_EFFECTS[r].format(c=col) for r in order if r in roles]
        rows = f"all {_rows(n)}"
        out.append(finding(
            "fail", f"{ref.label}.{col} is NULL in {rows}: " + "; ".join(effects),
            f"{col} is never filled: use another column that holds this fact "
            "(list them with `truequery context`), or tell the user the data "
            "has no values for it",
            {"table": ref.label, "column": col, "rows": n,
             "roles": sorted(roles)}))
    if skipped:
        why = (f"{_n(skipped)} of {_n(len(inputs))} input columns not checked: "
               + (reason or f"at most {MAX_COLUMNS} are checked per query"))
        out.append(finding("not_verified", why,
                           metrics={"checked": checked, "not_checked": skipped}))
    if not any(f.status == "fail" for f in out) and checked:
        out.append(finding("pass", f"no input column NULL in every row "
                           f"({_n(checked)} checked)",
                           metrics={"checked": checked}))
    return out


def _unparen(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _is_null_test(node) -> bool:
    """`<column> IS NULL` (not IS TRUE, IS FALSE or IS <value>)."""
    return (isinstance(node, exp.Is) and isinstance(node.expression, exp.Null)
            and isinstance(_unparen(node.this), exp.Column))


def _where_role(col) -> str:
    """The column's role in a WHERE: an IS NULL / IS NOT NULL test on it,
    or any other filter."""
    up = col.parent
    while isinstance(up, exp.Paren):
        up = up.parent
    if _is_null_test(up) and _unparen(up.this) is col:
        outer = up.parent
        while isinstance(outer, exp.Paren):
            outer = outer.parent
        return "filter_not_null" if isinstance(outer, exp.Not) else "filter_null"
    return "filter"


# Comparisons that are never true when their left side is NULL.
_DROPS_NULL = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In,
               exp.Like, exp.ILike, exp.Between)

_SIMPLE = (exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike, exp.GT, exp.GTE,
           exp.LT, exp.LTE, exp.Is, exp.Between)


def _conjuncts(where) -> list:
    out, stack = [], [where.this] if where is not None else []
    while stack:
        node = stack.pop(0)
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.And):
            stack[:0] = [node.this, node.expression]
        else:
            out.append(node)
    return out


def cond_sql(cond: exp.Expression, dialect: str) -> str:
    """A condition as people write it: `x IS NOT NULL`, not sqlglot's
    `NOT x IS NULL`."""
    inner = cond.this if isinstance(cond, exp.Not) else None
    if isinstance(inner, exp.Paren):
        inner = inner.this
    words = {exp.Is: "IS NOT", exp.Like: "NOT LIKE", exp.ILike: "NOT ILIKE"}
    for kind, word in words.items():
        if isinstance(inner, kind):
            return (f"{inner.this.sql(dialect=dialect)} {word} "
                    f"{inner.expression.sql(dialect=dialect)}")
    if isinstance(inner, exp.In) and not inner.args.get("query"):
        items = ", ".join(e.sql(dialect=dialect) for e in inner.expressions)
        return f"{inner.this.sql(dialect=dialect)} NOT IN ({items})"
    return cond.sql(dialect=dialect)


def _is_value_lookup(cond) -> bool:
    """`col = 'x'`, `col IN ('x', 'y')`, `col LIKE 'x%'`: a condition that
    looks up a value, where no match usually means a wrong value. Not a
    NULL test, a range, `<>` or a NOT: there, zero is often the answer."""
    if isinstance(cond, (exp.EQ, exp.Like, exp.ILike)):
        sides = (cond.this, cond.expression)
        return (any(isinstance(s, exp.Literal) for s in sides)
                and any(isinstance(s, exp.Column) for s in sides))
    if isinstance(cond, exp.In) and not cond.args.get("query"):
        values = cond.expressions or []
        return bool(values) and all(isinstance(v, exp.Literal) for v in values)
    return False


def filter_diagnosis(plan: Plan, runner, pii) -> tuple[str, dict]:
    """(text, metrics) naming the first top-level WHERE condition that
    matches 0 rows of its table; text is "" when there is no WHERE."""
    from truequery.resultcheck import _n, _rows
    scope = plan.root_scope if plan.ok else None
    select = getattr(scope, "expression", None)
    if not isinstance(select, exp.Select) or select.args.get("where") is None:
        return "", {}
    conds = _conjuncts(select.args["where"])
    checked = not_checked = 0
    capped = None   # why a condition's own query didn't run
    not_simple = 0
    for cond in conds[:MAX_CONDITIONS]:
        inner = cond.this if isinstance(cond, exp.Not) else cond
        cols = list(cond.find_all(exp.Column))
        refs = [resolve(c, scope, plan.catalog) for c in cols]
        simple = (isinstance(inner, _SIMPLE) and cols and all(refs)
                  and len({r.key[0] for r in refs}) == 1
                  and not cond.find(exp.Subquery, exp.Select, exp.Placeholder,
                                    exp.Parameter, exp.AggFunc, exp.Window)
                  and not (isinstance(inner, exp.In) and inner.args.get("query")))
        if not simple:
            not_checked += 1
            not_simple += 1
            continue
        ref = refs[0]
        hit = exp.Sum(this=exp.Case(ifs=[exp.If(this=cond.copy(),
                                                true=exp.Literal.number(1))],
                                    default=exp.Literal.number(0)))
        sql = (exp.select(exp.Count(this=exp.Star()), hit).from_(_table(ref))
               .sql(dialect=runner.dialect))
        res, why_not = runner.run(sql, f"empty-result filter on {ref.label}")
        if res is None:
            not_checked += 1
            capped = capped or why_not
            continue
        checked += 1
        total, matched = (int(v or 0) for v in res.rows[0])
        if total and not matched:
            text = (f"the WHERE condition on {ref.ident.name}"
                    if any(r.ident.name.lower() in pii(r.label) for r in refs)
                    else f"WHERE `{cond_sql(cond, runner.dialect)}`")
            return (f"{text} matches 0 of {_rows(total)} in {ref.label}",
                    {"conditions": len(conds), "conditions_checked": checked,
                     "zero_condition": checked + not_checked,
                     "zero_lookup": _is_value_lookup(cond)})
    not_checked += max(0, len(conds) - MAX_CONDITIONS)
    metrics = {"conditions": len(conds), "conditions_checked": checked}
    if not checked:
        if capped:
            return (f"which WHERE condition removed everything was not "
                    f"checked: {capped}", metrics)
        return ("no WHERE condition could be checked on its own table (only "
                "simple one-table conditions are)", metrics)
    text = (f"each of the {_n(checked)} WHERE condition"
            f"{'' if checked == 1 else 's'} checked matches rows on its own "
            "table, so their combination or a join removes everything")
    not_simple += max(0, len(conds) - MAX_CONDITIONS)
    parts = []
    if not_checked - not_simple > 0:
        parts.append(f"{_n(not_checked - not_simple)} not checked: {capped}")
    if not_simple:
        parts.append(f"{_n(not_simple)} not checked: not a simple one-table "
                     "condition" if len(conds) <= MAX_CONDITIONS else
                     f"{_n(not_simple)} not checked: not a simple one-table "
                     f"condition, or past the first {MAX_CONDITIONS}")
    if parts:
        text += f" ({'; '.join(parts)})"
    return text, metrics
