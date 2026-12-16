"""The SQL `init --from-db --measure` runs, one small class per dialect.

Every query is one SELECT that goes through the adapter's gate. Everything
is counted in the database: what comes back is counts, hashes, the
smallest and largest of a column, or a list of at most 50 distinct values.
Names are quoted everywhere. The shared class holds what the dialects
agree on; a dialect adds how it quotes, measures text and hashes it.
"""

from __future__ import annotations

from typing import NamedTuple

from truequery.facts import MAX_VALUE_CHARS, MAX_VALUES

# A prime below 2^31: ids spread over it evenly, and the product below
# stays within 64 bits.
_PRIME, _STEP = 2_147_483_647, 48_271

NUMBER, TEXT, DATE, OTHER = "number", "text", "date", "other"


class Query(NamedTuple):
    """A SELECT that gives one row, and the name of each of its cells. Both
    come from one list (`_one_row`), and the reader gets the cells by name,
    so no cell can be taken for its neighbour."""
    sql: str
    names: tuple


def _one_row(cells: dict, rest: str, first: str = "") -> Query:
    """`cells`: {name: expression}."""
    return Query(f"{first}SELECT {', '.join(cells.values())} {rest}", tuple(cells))


class Sql:
    name = ""
    quote = '"'
    binary = ()        # native types (a prefix) with nothing to list or join
    length = "LENGTH"

    def ident(self, name: str) -> str:
        q = self.quote
        return q + name.replace(q, q + q) + q

    def family(self, col) -> str:
        native = col.native_type.lower()
        if any(native.startswith(b) for b in self.binary):
            return OTHER
        return {"integer": NUMBER, "number": NUMBER, "boolean": NUMBER,
                "date": DATE, "timestamp": DATE}.get(col.logical_type, TEXT)

    def compares_as(self, col) -> str:
        """Columns of one family can still compare in different ways: those
        with the same word here, and the same `text_rule`, don't."""
        return ""

    # dialect pieces
    def not_digits(self, x: str) -> str:
        raise NotImplementedError

    def has_fraction(self, x: str) -> str:
        return f"{x} <> ROUND({x})"

    def spelled(self, x: str) -> tuple[str, str]:
        """(a text to list, what to group by) for one row per spelling,
        still compared under the column's own collation."""
        raise NotImplementedError

    def exact_min(self, x: str) -> str:
        """One spelling per value where the collation calls several equal."""
        raise NotImplementedError

    def text_hash(self, x: str) -> str:
        """A number from a text: equal where any collation could call the
        texts equal, and well spread."""
        raise NotImplementedError

    def as_number(self, x: str) -> str:
        raise NotImplementedError

    def rule(self, x: str) -> str:
        """An aggregate over a column's texts: which of them it calls equal."""
        raise NotImplementedError

    def rule_word(self, col, cell) -> str:
        """`rule`'s cell in a word: columns with the same one compare with a
        third in one way."""
        return str(cell).lower()

    def same_spelling(self, x: str, y: str) -> str:
        """Byte for byte."""
        raise NotImplementedError

    def text_rule(self, table: str, name: str) -> Query:
        """What decides which texts a column calls equal, and its first and
        last spelling: columns that agree on all three hold the same texts
        when a join says they do."""
        raise NotImplementedError

    # The tables with a column that says how its texts compare, where a join
    # goes by its left side's column; "" where the order makes no difference.
    ordered = ""

    # queries
    def count(self, table: str) -> Query:
        return _one_row({"rows": "COUNT(*)"}, f"FROM {table}")

    def column_facts(self, table: str, cols: list[tuple[str, str]]) -> Query:
        """One scan: `rows`, then per (name, family) the cells (name, what):
        not NULL, distinct, and what the family has."""
        cells = {"rows": "COUNT(*)"}
        for name, family in cols:
            x = self.ident(name)
            cells[name, "filled"] = f"COUNT({x})"
            if family == OTHER:
                continue
            cells[name, "distinct"] = f"COUNT(DISTINCT {x})"
            if family == TEXT:
                cells[name, "longest"] = f"MAX({self.length}({x}))"
                cells[name, "not digits"] = \
                    f"COUNT(CASE WHEN {self.not_digits(x)} THEN 1 END)"
            else:
                cells[name, "min"], cells[name, "max"] = f"MIN({x})", f"MAX({x})"
            if family == NUMBER:
                cells[name, "fractions"] = \
                    f"COUNT(CASE WHEN {self.has_fraction(x)} THEN 1 END)"
        return _one_row(cells, f"FROM {table}")

    def values(self, table: str, name: str, family: str) -> str:
        """Every distinct value, when there are few: one more than the
        limit, each cut one character past the limit, so both show."""
        x = self.ident(name)
        if family == TEXT:
            return (f"SELECT SUBSTR({self.exact_min(x)}, 1, {MAX_VALUE_CHARS + 1}) "
                    f"AS v FROM {table} WHERE {x} IS NOT NULL GROUP BY {x} "
                    f"ORDER BY 1 LIMIT {MAX_VALUES + 1}")
        return (f"SELECT DISTINCT {x} AS v FROM {table} WHERE {x} IS NOT NULL "
                f"ORDER BY 1 LIMIT {MAX_VALUES + 1}")

    def distinct_rows(self, table: str, cols: list[str]) -> Query:
        xs = [self.ident(c) for c in cols]
        listed = ", ".join(f"{x} AS v{i}" for i, x in enumerate(xs))
        return _one_row({"rows": "COUNT(*)"}, (
            f"FROM (SELECT DISTINCT {listed} FROM {table} WHERE "
            f"{' AND '.join(f'{x} IS NOT NULL' for x in xs)}) d"))

    # Two sides of a join. `cols` are (name, family). A side is listed once
    # per spelling, not per value: the join may tell apart what the
    # column's own collation calls equal, or the other way round.
    def _sides(self, a, a_cols, b, b_cols) -> tuple[str, str]:
        def side(table, cols) -> str:
            xs = [(self.ident(c), f) for c, f in cols]
            both = [self.spelled(x) if f == TEXT else (x, x) for x, f in xs]
            listed = ", ".join(f"{v} AS v{i}" for i, (v, _by) in enumerate(both))
            return (f"SELECT {listed}, COUNT(*) AS n FROM {table} WHERE "
                    + " AND ".join(f"{x} IS NOT NULL" for x, _f in xs)
                    + f" GROUP BY {', '.join(by for _v, by in both)}")
        on = " AND ".join(f"x.v{i} = y.v{i}" for i in range(len(a_cols)))
        return (f"WITH x AS ({side(a, a_cols)}), y AS ({side(b, b_cols)}) ",
                f"FROM x JOIN y ON {on}")

    def match(self, a: str, a_cols: list, b: str, b_cols: list) -> Query:
        """One row about joining `a` to `b`, compared by the database (its
        collations, its type rules), all from one look at the data. For each
        side, as (side, what): distinct values, rows with one, the most rows
        a value has, values with more than one, spellings, and how many
        distinct values meet one of the other side. Of those that do, the
        rows, the most one has and how many have more than one, right where
        each meets one spelling of the other side (`joined_rows` else). And
        `pairs` of spellings that meet, and how many of them are one spelling
        (`alike`). A text column's side also has its `rule`."""
        sides, joined = self._sides(a, a_cols, b, b_cols)
        count = ("SELECT COUNT(*) AS d{0}, SUM(n) AS r{0}, MAX(n) AS m{0}, "
                 "SUM(CASE WHEN n > 1 THEN 1 ELSE 0 END) AS u{0}, SUM(k) AS s{0} FROM ")
        every = [f"v{i}" for i in range(len(a_cols))]
        texts = {s: len(cols) == 1 and cols[0][1] == TEXT
                 for s, cols in (("x", a_cols), ("y", b_cols))}
        # Numbers are written in one way; a number and a text aren't compared.
        alike = "COUNT(*)" if not any(texts.values()) else "0" if not all(
            texts.values()) else "SUM(CASE WHEN " + self.same_spelling(
            "x.v0", "y.v0") + " THEN 1 ELSE 0 END)"

        def own(side: str, cols) -> str:
            rule = f", {self.rule('v0')} AS t" if texts[side] else ""
            values = (f"SELECT SUM(n) AS n, COUNT(*) AS k{rule} FROM {side} GROUP BY "
                      f"{', '.join(every)}") if any(f == TEXT for _c, f in cols) \
                else f"SELECT n, 1 AS k FROM {side}"
            counts = count.format(side)
            if rule:
                counts = counts.replace(" FROM ", f", MAX(t) AS t{side} FROM ")
            return f"({counts}({values}) g{side}) o{side}"

        def met(side: str) -> str:
            if len(every) == 1:
                return f"COUNT(DISTINCT {side}.v0)"
            listed = ", ".join(f"{side}.{v}" for v in every)
            return f"(SELECT COUNT(*) FROM (SELECT DISTINCT {listed} {joined}) e{side})"
        cells = {(side, what): f"{letter}{s}" for side, s in (("a", "x"), ("b", "y"))
                 for what, letter in (("distinct", "d"), ("rows", "r"), ("most", "m"),
                                      ("repeated", "u"), ("spellings", "s"),
                                      ("met", "e"), ("met_rows", "jr"), ("met_most", "jm"),
                                      ("met_repeated", "ju"))}
        cells |= {(side, "rule"): f"t{s}" for side, s in (("a", "x"), ("b", "y"))
                  if texts[s]}
        rows = ", ".join(
            f"SUM({s}.n) AS jr{s}, MAX({s}.n) AS jm{s}, "
            f"SUM(CASE WHEN {s}.n > 1 THEN 1 ELSE 0 END) AS ju{s}" for s in "xy")
        return _one_row({**cells, "pairs": "pairs", "alike": "alike"}, (
            f"FROM {own('x', a_cols)}, {own('y', b_cols)}, "
            f"(SELECT COUNT(*) AS pairs, {alike} AS alike, {met('x')} AS ex, {met('y')} AS ey, "
            f"{rows} {joined}) j"), first=sides)

    def joined_rows(self, a: str, a_cols: list, b: str, b_cols: list,
                    of_a: bool) -> Query:
        """On the join itself: how many spellings of one side meet the
        other (`values`), the rows they meet there, the most one meets, how
        many meet more than one (`repeated`). `of_a`: the rows of `a` that a
        value of `b` meets."""
        sides, joined = self._sides(a, a_cols, b, b_cols)
        one, other, cols = ("y", "x", b_cols) if of_a else ("x", "y", a_cols)
        by = ", ".join(self.spelled(f"{one}.v{i}")[1] if f == TEXT else f"{one}.v{i}"
                       for i, (_c, f) in enumerate(cols))
        return _one_row({"values": "COUNT(*)", "rows": "SUM(n)", "most": "MAX(n)",
                         "repeated": "SUM(CASE WHEN n > 1 THEN 1 ELSE 0 END)"},
                        f"FROM (SELECT SUM({other}.n) AS n {joined} GROUP BY {by}) g",
                        first=sides)

    def numeric(self, name: str, digits: bool) -> str:
        x = self.ident(name)
        return self.as_number(x) if digits else x

    def matched_shifted(self, a: str, a_num: str, b: str, b_num: str,
                        shift: int) -> Query:
        """Distinct numbers of one side found in the other after adding
        `shift` to them: how many would be found by chance."""
        return _one_row({"found": "COUNT(*)"}, (
            f"FROM (SELECT DISTINCT {a_num} + {shift} AS v "
            f"FROM {a} WHERE {a_num} IS NOT NULL) x JOIN (SELECT DISTINCT "
            f"{b_num} AS v FROM {b} WHERE {b_num} IS NOT NULL) y ON x.v = y.v"))

    def ranges(self, table: str, nums: dict[str, str]) -> Query:
        """`nums`: {column: its number}; cells (column, "min" or "max")."""
        return _one_row({(c, f.lower()): f"{f}({n})" for c, n in nums.items()
                         for f in ("MIN", "MAX")}, f"FROM {table}")

    def first_numbers(self, table: str, num: str, limit: int) -> str:
        """A column's smallest distinct numbers."""
        return (f"SELECT DISTINCT {num} AS v FROM {table} WHERE {num} IS NOT NULL "
                f"ORDER BY 1 LIMIT {limit}")

    def sketch(self, table: str, name: str, family: str, digits: bool,
               limit: int) -> str:
        """The smallest hashes of a column's distinct values."""
        x = self.ident(name)
        h = (f"ABS({self.numeric(name, digits)}) % {_PRIME} * {_STEP} % {_PRIME}"
             if family == NUMBER or digits else self.text_hash(x))
        return (f"SELECT DISTINCT {h} AS h FROM {table} WHERE {x} IS NOT NULL "
                f"ORDER BY 1 LIMIT {limit}")


class SQLiteSql(Sql):
    name = "sqlite"
    binary = ("blob", "json")
    # SQLite has no hash function: the length and the code points of the
    # first 4 and last 8 characters, each times its own large odd number.
    # Texts that differ only in the middle collide; the database then
    # confirms or drops what the sketch let through.
    _WEIGHTS = (1_000_003, 777_767_777, 479_001_599, 715_827_883, 331_804_471,
                613_651_349, 915_827_887, 109_951_163, 845_100_401, 270_270_271,
                573_259_391, 982_451_653)
    ordered = "SELECT name FROM sqlite_master WHERE sql LIKE '%collate%'"
    _PLACES = (1, 2, 3, 4, -1, -2, -3, -4, -5, -6, -7, -8)

    def compares_as(self, col):
        # The affinity. No type at all still holds numbers as numbers.
        native = col.native_type.upper()
        return "" if self.family(col) != TEXT else \
            "text" if any(w in native for w in ("CHAR", "CLOB", "TEXT")) else \
            "number" if native else "any"

    def rule(self, x):
        # No catalog says a column's collation, its own values do: whether
        # one equals itself in capitals, or with a space after it.
        return (f"MAX(({x} = UPPER({x}) AND {x} COLLATE BINARY <> UPPER({x})) OR "
                f"({x} = LOWER({x}) AND {x} COLLATE BINARY <> LOWER({x}))) + "
                f"2 * MAX({x} = {x} || ' ')")

    def rule_word(self, col, cell):
        return f"{('binary', 'nocase', 'rtrim', 'loose')[int(cell or 0)]} " \
            f"{self.compares_as(col)}"

    def same_spelling(self, x, y):
        return f"{x} COLLATE BINARY = {y}"

    def text_rule(self, table, name):
        x = self.ident(name)
        return _one_row({"rule": self.rule(x),
            "first": f"MIN({x} COLLATE BINARY)", "last": f"MAX({x} COLLATE BINARY)"},
            f"FROM {table} WHERE {x} IS NOT NULL")

    def not_digits(self, x):
        return f"{x} GLOB '*[^0-9]*' OR {x} = ''"

    def has_fraction(self, x):
        # ROUND gives a float, which can't hold every large whole number.
        return f"TYPEOF({x}) <> 'integer' AND {x} <> ROUND({x})"

    def spelled(self, x):
        return x, f"{x} COLLATE BINARY"

    def exact_min(self, x):
        return f"MIN({x} COLLATE BINARY)"

    def as_number(self, x):
        return f"CAST({x} AS INTEGER)"

    def text_hash(self, x):
        terms = [f"LENGTH({x}) * 1000000007"]
        terms += [f"COALESCE(UNICODE(SUBSTR(LOWER({x}), {p}, 1)), 0) * {w}"
                  for p, w in zip(self._PLACES, self._WEIGHTS)]
        return f"({' + '.join(terms)}) % {_PRIME}"


class MySQLSql(Sql):
    name = "mysql"
    quote = "`"
    length = "CHAR_LENGTH"
    binary = ("blob", "tinyblob", "mediumblob", "longblob", "binary",
              "varbinary", "bit", "json", "geometry", "point", "linestring",
              "polygon", "multi", "geomcollection", "vector")

    def compares_as(self, col):
        return "float" if col.native_type.lower().startswith(
            ("float", "double", "real")) else ""

    def rule(self, x):
        return f"MIN(COLLATION({x}))"

    def same_spelling(self, x, y):
        return f"CAST({x} AS BINARY) = CAST({y} AS BINARY)"

    def text_rule(self, table, name):
        x = self.ident(name)
        return _one_row({"rule": self.rule(x), **{
            what: f"HEX({f}(CAST({x} AS BINARY)))" for what, f in (
                ("first", "MIN"), ("last", "MAX"))}},
            f"FROM {table} WHERE {x} IS NOT NULL")

    def _text(self, x):
        return f"CONVERT({x} USING utf8mb4)"

    def not_digits(self, x):
        return f"{self._text(x)} REGEXP '[^0-9]' OR {self._text(x)} = ''"

    def spelled(self, x):
        return f"MIN({x})", f"CAST({x} AS BINARY)"

    def exact_min(self, x):
        return f"MIN({self._text(x)} COLLATE utf8mb4_bin)"

    def as_number(self, x):
        return f"CAST({x} AS UNSIGNED)"

    def text_hash(self, x):
        # The loosest collation (accents, case and trailing spaces don't
        # count): whatever the columns' own collations call equal hashes
        # the same.
        return (f"CRC32(WEIGHT_STRING(RTRIM({self._text(x)}) "
                "COLLATE utf8mb4_0900_ai_ci))")


DIALECTS = {"sqlite": SQLiteSql, "mysql": MySQLSql}
