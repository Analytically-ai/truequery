"""The SQL `init --from-db --measure` runs, one small class per dialect.

Every query is one SELECT that goes through the adapter's gate. Everything
is counted in the database: what comes back is counts, hashes, the
smallest and largest of a column, or a list of at most 50 distinct values.
Names are quoted everywhere. The shared class holds what the dialects
agree on; a dialect adds how it quotes, measures text and hashes it.
"""

from __future__ import annotations

from truequery.facts import MAX_VALUE_CHARS, MAX_VALUES

# A prime below 2^31: ids spread over it evenly, and the product below
# stays within 64 bits.
_PRIME, _STEP = 2_147_483_647, 48_271

NUMBER, TEXT, DATE, OTHER = "number", "text", "date", "other"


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

    # queries
    def count(self, table: str) -> str:
        return f"SELECT COUNT(*) FROM {table}"

    def column_facts(self, table: str, cols: list[tuple[str, str]]) -> str:
        """One scan: the row count, then four numbers per (name, family):
        not NULL, distinct, and two that depend on the family: smallest
        and largest (dates), the same and a count with a fraction
        (numbers: five in all), longest and a count that isn't all digits
        (text)."""
        parts = ["COUNT(*)"]
        for name, family in cols:
            x = self.ident(name)
            parts.append(f"COUNT({x})")
            if family == OTHER:
                continue
            parts.append(f"COUNT(DISTINCT {x})")
            if family == TEXT:
                parts += [f"MAX({self.length}({x}))",
                          f"COUNT(CASE WHEN {self.not_digits(x)} THEN 1 END)"]
            else:
                parts += [f"MIN({x})", f"MAX({x})"]
            if family == NUMBER:
                parts.append(f"COUNT(CASE WHEN {self.has_fraction(x)} THEN 1 END)")
        return f"SELECT {', '.join(parts)} FROM {table}"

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

    def _groups(self, cols: list[str], shift: int = 0) -> tuple[str, str]:
        xs = [self.ident(c) for c in cols]
        return (", ".join(f"{x}{f' + {shift}' if shift else ''} AS v{i}"
                          for i, x in enumerate(xs)),
                " AND ".join(f"{x} IS NOT NULL" for x in xs))

    def distinct_rows(self, table: str, cols: list[str]) -> str:
        listed, present = self._groups(cols)
        return (f"SELECT COUNT(*) FROM (SELECT DISTINCT {listed} FROM {table} "
                f"WHERE {present}) d")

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

    def match(self, a: str, a_cols: list, b: str, b_cols: list) -> str:
        """One row about joining `a` to `b`, compared by the database (its
        collations, its type rules), all from one look at the data. For each
        side: distinct values, rows with one, the most rows a value has,
        values with more than one, spellings. Then: pairs of spellings that
        meet, and how many distinct values of each side meet one."""
        sides, joined = self._sides(a, a_cols, b, b_cols)
        count = ("SELECT COUNT(*) AS d{0}, SUM(n) AS r{0}, MAX(n) AS m{0}, "
                 "SUM(CASE WHEN n > 1 THEN 1 ELSE 0 END) AS u{0}, SUM(k) AS s{0} FROM ")
        every = [f"v{i}" for i in range(len(a_cols))]

        def own(side: str, cols) -> str:
            values = (f"SELECT SUM(n) AS n, COUNT(*) AS k FROM {side} GROUP BY "
                      f"{', '.join(every)}") if any(f == TEXT for _c, f in cols) \
                else f"SELECT n, 1 AS k FROM {side}"
            return f"({count.format(side)}({values}) g{side}) o{side}"

        def met(side: str) -> str:
            if len(every) == 1:
                return f"COUNT(DISTINCT {side}.v0)"
            listed = ", ".join(f"{side}.{v}" for v in every)
            return f"(SELECT COUNT(*) FROM (SELECT DISTINCT {listed} {joined}) e{side})"
        return (f"{sides}SELECT * FROM {own('x', a_cols)}, {own('y', b_cols)}, "
                f"(SELECT COUNT(*) AS pairs, {met('x')} AS mx, {met('y')} AS my "
                f"{joined}) j")

    def joined_rows(self, a: str, a_cols: list, b: str, b_cols: list,
                    of_a: bool) -> str:
        """On the join itself: how many spellings of one side meet the
        other, the rows they meet there, the most one meets, how many meet
        more than one. `of_a`: the rows of `a` that a value of `b` meets."""
        sides, joined = self._sides(a, a_cols, b, b_cols)
        one, other, cols = ("y", "x", b_cols) if of_a else ("x", "y", a_cols)
        by = ", ".join(self.spelled(f"{one}.v{i}")[1] if f == TEXT else f"{one}.v{i}"
                       for i, (_c, f) in enumerate(cols))
        return (f"{sides}SELECT COUNT(*), SUM(n), MAX(n), SUM(CASE WHEN n > 1 "
                f"THEN 1 ELSE 0 END) FROM (SELECT SUM({other}.n) AS n {joined} "
                f"GROUP BY {by}) g")

    def numeric(self, name: str, digits: bool) -> str:
        x = self.ident(name)
        return self.as_number(x) if digits else x

    def matched_shifted(self, a: str, a_num: str, b: str, b_num: str,
                        shift: int) -> str:
        """`matched` on numbers, after adding `shift` to one side: how many
        would be found by chance."""
        return (f"SELECT COUNT(*) FROM (SELECT DISTINCT {a_num} + {shift} AS v "
                f"FROM {a} WHERE {a_num} IS NOT NULL) x JOIN (SELECT DISTINCT "
                f"{b_num} AS v FROM {b} WHERE {b_num} IS NOT NULL) y ON x.v = y.v")

    def ranges(self, table: str, nums: list[str]) -> str:
        return ("SELECT " + ", ".join(f"MIN({n}), MAX({n})" for n in nums)
                + f" FROM {table}")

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
    _PLACES = (1, 2, 3, 4, -1, -2, -3, -4, -5, -6, -7, -8)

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
