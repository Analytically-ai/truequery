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
                parts.append(f"COUNT(CASE WHEN {x} <> ROUND({x}) THEN 1 END)")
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

    def rows_per_value(self, table: str, cols: list[str]) -> str:
        """Values, their rows, the most rows one has, how many have more
        than one."""
        _listed, present = self._groups(cols)
        by = ", ".join(self.ident(c) for c in cols)
        return ("SELECT COUNT(*), SUM(n), MAX(n), SUM(CASE WHEN n > 1 THEN 1 "
                f"ELSE 0 END) FROM (SELECT COUNT(*) AS n FROM {table} WHERE "
                f"{present} GROUP BY {by}) g")

    def matched(self, a: str, a_cols: list[str], b: str, b_cols: list[str]) -> str:
        """How many distinct values of `a_cols` are in `b_cols`, compared by
        the database (its collation, its type rules)."""
        a_list, a_there = self._groups(a_cols)
        b_list, b_there = self._groups(b_cols)
        on = " AND ".join(f"x.v{i} = y.v{i}" for i in range(len(a_cols)))
        return (f"SELECT COUNT(*) FROM (SELECT DISTINCT {a_list} FROM {a} WHERE "
                f"{a_there}) x JOIN (SELECT DISTINCT {b_list} FROM {b} WHERE "
                f"{b_there}) y ON {on}")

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
