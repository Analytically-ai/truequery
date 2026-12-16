"""Which columns of a query's result hold a column a contract marks `pii`.

`trace` follows each output column back to the tables it is read from:
through CTEs (also recursive, or named like the table they read), subqueries,
column lists, UNIONs, joins and stars. Two rules keep it on the safe side:
an expression that mentions a marked column is marked, and where the columns
can't be told apart (a star beside a UNION, a query that can't be parsed) all
of them are. `resultcheck.masked_columns` also goes by name (`by_name`), so a
shape this misses is no worse off than with names alone. Limits: a view isn't
looked into (it needs its own contract), and a UNION of `*` from two tables
that mark the same columns is taken to list them in the same order.
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp


class _EveryName(frozenset):
    why = ""        # why every name counts, when it isn't a mark

    def __contains__(self, name) -> bool:
        return True

    def __bool__(self) -> bool:
        return True


EVERY_NAME = _EveryName()


def every_name(why: str) -> frozenset:
    """EVERY_NAME with the reason to show beside a value that is hidden."""
    out = _EveryName()
    out.why = why
    return out


_NUMBERED = re.compile(r"(?:[:_]\d+)+$")     # `email:1`, the engine's second `email`


class Column:
    """One output column, or a star (`names`: the marked ones in it)."""
    __slots__ = ("name", "marked", "names")

    def __init__(self, name: str, marked: bool, names=None) -> None:
        self.name, self.marked, self.names = name, marked, names

    def says(self, name: str) -> bool:
        if not self.marked:
            return False
        if self.names is None:
            return self.name in (name, _NUMBERED.sub("", name))
        return name in self.names or _NUMBERED.sub("", name) in self.names

    def key(self):
        return (self.name, self.marked, None if self.names is None
                else "*" if self.names is EVERY_NAME else self.names)


def _star(names) -> Column:
    return Column("*", bool(names), names if names is EVERY_NAME
                  else frozenset(names))


def _unplaced(columns: list) -> list:
    """The same columns, known by name only."""
    if any(c.names is EVERY_NAME or c.marked and not c.name for c in columns):
        return [_star(EVERY_NAME)]
    names: set = set()
    for c in columns:
        names |= c.names or (frozenset({c.name}) if c.marked else frozenset())
    return [_star(names)]


def _own_name(node) -> str:
    """The name an output column has for sure; the engine makes up others."""
    return node.alias_or_name.lower() if isinstance(
        node, (exp.Alias, exp.Column)) else ""


def says(columns: list, name: str) -> bool:
    """Whether `name`, read from `columns`, may be a marked one. An
    expression without an alias answers to every name no other column has:
    the engine makes one up for it."""
    if any(c.says(name) for c in columns):
        return True
    return any(c.marked and c.names is None and not c.name for c in columns) and (
        not any(c.names is None and c.name == name for c in columns))


def _any(columns: list) -> bool:
    return any(c.marked for c in columns)


def _arg(node, name: str):
    return node.args.get(name) or node.args.get(name + "_")


def _is_star(node) -> bool:
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star))


class _Trace:
    def __init__(self, marks) -> None:
        self.marks = marks            # table name -> its marked columns
        self.seen: set = set()        # every marked name of the tables read

    def table(self, name: str) -> frozenset:
        found = self.marks(name)
        if found is not EVERY_NAME:
            found = frozenset(found)
            self.seen |= found
        return found

    def query(self, node, env: dict, outer: list) -> list:
        while isinstance(node, (exp.Subquery, exp.Paren)) and not (
                node.args.get("pivots")):
            env = self.ctes(node, env, outer)
            node = node.this
        env = self.ctes(node, env, outer)
        if isinstance(node, exp.SetOperation):
            return self.union(node, [self.query(node.this, env, outer),
                                     self.query(node.expression, env, outer)])
        if isinstance(node, exp.Select):
            return self.select(node, env, outer)
        if isinstance(node, exp.Table):
            return self.source(node, env, [outer])[1]
        marked = any(self.table(t.name) for t in node.find_all(exp.Table)) or (
            any(self.expression(c, env, outer)
                for c in node.find_all(exp.Column, exp.Dot)))
        return [_star(EVERY_NAME if marked else ())]

    def ctes(self, node, env: dict, outer: list) -> dict:
        with_ = _arg(node, "with")
        if with_ is None:
            return env
        env = dict(env)
        # SQLite lets a CTE read a later one: not followed, only marked.
        for at, cte in enumerate(with_.expressions):
            for later in with_.expressions[at + 1:]:
                name = later.alias_or_name.lower()
                if any(t.name.lower() == name and not t.args.get("db")
                       for t in cte.find_all(exp.Table)) and any(
                        self.table(t.name) or _any(env.get(t.name.lower(), []))
                        for t in later.find_all(exp.Table)):
                    env[name] = [_star(EVERY_NAME)]
        for cte in with_.expressions:
            name, alias = cte.alias_or_name.lower(), cte.args.get("alias")
            body = cte.this
            if with_.args.get("recursive") and isinstance(body, exp.SetOperation):
                inner = {**env, name: self.renamed(
                    self.query(body.this, env, outer), alias)}
                for _ in range(12):      # what is marked can only grow
                    now = self.renamed(self.query(body, inner, outer), alias)
                    if [c.key() for c in now] == [c.key() for c in inner[name]]:
                        break
                    inner[name] = now
                else:
                    if _any(inner[name]):
                        inner[name] = [_star(EVERY_NAME)]
                env[name] = inner[name]
            else:
                env[name] = self.renamed(self.query(body, env, outer), alias)
        return env

    @staticmethod
    def renamed(columns: list, alias) -> list:
        names = [c.name.lower() for c in (
            alias.args.get("columns") or [])] if alias else []
        if not names:
            return columns
        if any(c.names is not None for c in columns) or len(names) > len(columns):
            return [Column(n, _any(columns)) for n in names] + (
                [_star(EVERY_NAME)] if _any(columns) else [])
        return [Column(names[i] if i < len(names) else c.name, c.marked)
                for i, c in enumerate(columns)]

    @staticmethod
    def union(node, sides: list) -> list:
        left, right = sides
        if not _any(right) and not node.args.get("by_name"):
            return left
        if [c.key() for c in left] == [c.key() for c in right]:
            return left
        if node.args.get("by_name"):
            return _unplaced(left + right)
        if any(c.names is not None for c in left + right) or (
                len(left) != len(right)):
            return [_star(EVERY_NAME)]      # no telling which is where
        return [Column(a.name, a.marked or b.marked)
                for a, b in zip(left, right)]

    def source(self, node, env: dict, scopes: list) -> tuple[str, list]:
        """(the name a FROM item goes by, its columns)."""
        alias = node.args.get("alias")
        name = node.alias_or_name.lower()
        if isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier):
            found = env.get(node.name.lower()) if not node.args.get("db") else None
            columns = found if found is not None else [_star(self.table(node.name))]
        elif isinstance(node, exp.Subquery):
            columns = self.query(node, env, scopes)
        elif isinstance(node, exp.Lateral) and isinstance(node.this, exp.Subquery):
            columns = self.query(node.this, env, scopes)
        else:      # VALUES, UNNEST, a table function: what goes in comes out
            marked = any(self.expression(c, env, scopes)
                         for c in node.find_all(exp.Column, exp.Subquery, exp.Dot))
            columns = [_star(EVERY_NAME if marked else ())]
        if node.args.get("pivots") and _any(columns):
            columns = [_star(EVERY_NAME)]
        return name, self.renamed(columns, alias)

    def select(self, node, env: dict, outer: list) -> list:
        here: list = []
        listed: list = []         # `lower(email) AS m, m || 'x'`: m, so far
        scopes = [here, [("", listed)], *outer]
        shared: set = set()       # columns a join returns once, for both sides
        merged = False            # ... so `*` has fewer columns than its tables
        items = [from_.this] if (from_ := _arg(node, "from")) else []

        def joined(of) -> list:
            nonlocal merged
            joins = of.args.get("joins") or []
            for j in joins:
                shared.update(c.name.lower() for c in j.args.get("using") or [])
                if j.args.get("using") or j.args.get("method") or str(
                        j.args.get("kind") or "").upper() in ("SEMI", "ANTI"):
                    merged = True
                if str(j.args.get("method") or "").upper() == "NATURAL":
                    shared.add("*")
            return [j.this for j in joins]
        items += joined(node)
        items += node.args.get("laterals") or []
        while items:
            item = items.pop(0)
            if isinstance(item, exp.Paren) or isinstance(item, exp.Subquery) and (
                    isinstance(item.this, exp.Table)):     # FROM (a JOIN b)
                items = [item.this, *items]
                continue
            items = joined(item) + items
            here.append(self.source(item, env, scopes))
        if merged:
            # Either side's mark counts for a column both share.
            both = set()
            for _, columns in here:
                for c in columns:
                    found = c.names if c.names is not None else (
                        {c.name} if c.marked else set())
                    both |= set() if found is EVERY_NAME else found
            if "*" not in shared:
                both = {n for n in both if n in shared}
            here[:] = [(name, _unplaced(columns + [_star(both)]))
                       for name, columns in here]
        out: list = []
        for p in node.expressions:
            if _is_star(p):
                out += _unplaced(self.star(p, env, scopes)) if merged else (
                    self.star(p, env, scopes))
            elif p.find(exp.Columns) is not None:     # DuckDB's COLUMNS('e.*')
                out.append(_star(EVERY_NAME if any(
                    _any(c) for _, c in here) else ()))
            else:
                out.append(Column(_own_name(p), self.expression(p, env, scopes)))
                if isinstance(p, exp.Alias):
                    listed.append(out[-1])
        return out

    def star(self, node, env: dict, scopes: list) -> list:
        inner = node if isinstance(node, exp.Star) else node.this
        of = node.table.lower() if isinstance(node, exp.Column) else ""
        out = [c for name, columns in scopes[0] if of in ("", name)
               for c in columns]
        if of and not any(name == of for name, _ in scopes[0]) and any(
                _any(c) for _, c in scopes[0]):
            out = [_star(EVERY_NAME)]
        changed = [*(_arg(inner, "replace") or []), *(inner.args.get("rename") or [])]
        if not (changed or _arg(inner, "except")):
            return out
        # EXCLUDE, REPLACE, RENAME: the same columns by name, no longer by place.
        return _unplaced(out + [Column(_own_name(c), self.expression(c, env, scopes))
                                for c in changed])

    def expression(self, node, env: dict, scopes: list) -> bool:
        """Whether a value computed by `node` may show a marked column."""
        stack = [node]
        while stack:
            at = stack.pop()
            if isinstance(at, (exp.Subquery, exp.Select, exp.SetOperation)):
                if _any(self.query(at, env, scopes)):
                    return True
                continue
            if isinstance(at, exp.Column) and self.column(at, scopes):
                return True
            if isinstance(at, exp.PositionalColumn) and any(
                    _any(columns) for _, columns in scopes[0]):
                return True
            if isinstance(at, exp.Dot) and any(
                    self.named(i.name.lower(), scopes) for i in at.find_all(
                        exp.Identifier)):      # DuckDB's `p.email.lower()`
                return True
            stack += [c for c in at.iter_expressions()]
        return False

    @staticmethod
    def named(name: str, scopes: list) -> bool:
        """Whether a bare `name` is a marked column, or a table that has one."""
        return any(source == name and _any(columns) or says(columns, name)
            for scope in scopes for source, columns in scope)

    def column(self, node, scopes: list) -> bool:
        of, name = node.table.lower(), node.name.lower()
        if not of and not isinstance(node.this, exp.Star):
            return self.named(name, scopes)
        known = False
        for scope in scopes:
            for source, columns in scope:
                if of and source != of:
                    continue
                known = known or bool(of)
                if isinstance(node.this, exp.Star) and _any(columns) or says(
                        columns, name):
                    return True
        # `row.email`, a field of a column, or a source that isn't here.
        return not known and bool(of) and any(
            p.name.lower() in self.seen or self.named(p.name.lower(), scopes)
            for p in node.parts if isinstance(p, exp.Identifier))


def trace(sql: str, dialect: str, marks) -> list | None:
    """The output columns of `sql`, each marked or not; None when the query
    can't be followed. `marks(table name)` gives a table's marked columns."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
        for table in tree.find_all(exp.Table):
            table.name
        return _Trace(marks).query(tree, {}, [])
    except (sqlglot.errors.SqlglotError, RecursionError, AttributeError,
            TypeError, ValueError, KeyError):
        return None


def positions(columns: list, names: list) -> set[int]:
    """Which of a result's columns (its `names`, in order) are marked."""
    width, everything = len(names), set(range(len(names)))
    if not _any(columns):
        return set()
    stars = [i for i, c in enumerate(columns) if c.names is not None]
    if not stars:
        return {i for i, c in enumerate(columns) if c.marked} if (
            len(columns) == width) else everything
    first, after = stars[0], len(columns) - stars[-1] - 1
    if first + after > width:
        return everything
    out = {i for i in range(first) if columns[i].marked}
    out |= {width - after + i for i in range(after)
            if columns[len(columns) - after + i].marked}
    middle = columns[first:len(columns) - after]
    between = range(first, width - after)
    if any(c.marked and c.names is None and not c.name for c in middle):
        return out | set(between)       # an unnamed expression between stars
    return out | {i for i in between
                  if any(c.says(str(names[i]).lower()) for c in middle)}


def by_name(sql: str, dialect: str, columns: list, marks) -> set[int]:
    """The columns whose name is a marked one of any table read, or an alias
    over one anywhere in the query; and, when the SELECT list lines up with
    the result, those whose expression mentions one. Coarser than `trace`
    and independent of it: a column either of them finds is hidden."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
        while isinstance(tree, exp.Subquery):
            tree = tree.this
        names: set = set()
        for table in {t.name for t in tree.find_all(exp.Table) if t.name}:
            names |= marks(table)
    except (sqlglot.errors.SqlglotError, RecursionError, AttributeError,
            TypeError):
        return set(range(len(columns)))

    def mentions(node) -> bool:
        return any(c.name.lower() in names for c in node.find_all(exp.Column))
    aliases = list(tree.find_all(exp.Alias)) if names else []
    while True:
        more = {a.alias.lower() for a in aliases if mentions(a.this)} - names
        if not more:
            break
        names |= more
    out = {i for i, c in enumerate(columns) if str(c).lower() in names}
    items = tree.expressions if isinstance(tree, exp.Select) else []
    if len(items) == len(columns) and not any(p.find(exp.Star) for p in items):
        out |= {i for i, p in enumerate(items) if mentions(p)}
    return out


def feeds(sql: str, dialect: str, marked) -> frozenset:
    """`marked` output names plus the names of the columns they are made
    of: for a file that builds a dataset whose contract marks them."""
    if marked is EVERY_NAME or not marked:
        return marked
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except (sqlglot.errors.SqlglotError, RecursionError):
        return EVERY_NAME
    names = {str(n).lower() for n in marked}
    for cte in tree.find_all(exp.CTE, exp.Subquery):
        alias = cte.args.get("alias")
        if alias and alias.args.get("columns"):
            return EVERY_NAME
    while True:
        more = {c.name.lower() for a in tree.find_all(exp.Alias)
                if a.alias.lower() in names for c in a.this.find_all(exp.Column)}
        if more <= names:
            return frozenset(names)
        names |= more
