"""Small random databases, and every number `init --from-db --measure`
stores about them checked against plain SQL written apart from the
product's: one question a query, nothing read by position but its first
cell. For SQLite and MySQL; the same seed gives the same database."""

from __future__ import annotations

import os
import random
import re
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal

# Names like the ones the product gives its own cells, and awkward ones.
NAMES = ("rows", "n", "v0", "x", "y", "pairs", "distinct", "min", "max", "filled",
         "longest", "fractions", "not digits", "count", "dx", "ry", "select",
         "quote\"d", "tick`ed", "Größe", "a.b", "status",
         "product", "total", "made_on", "Status_2", "ref")
TABLES = ("customers", "orders", "order items", "x", "y", "archive")
SIZES = (0, 1, 3, 22, 40, 40, 70, 70)


def text(rng: random.Random, n: int) -> str:
    return rng.choice((f"C-{n:03d}", f"c-{n:03d}")) if rng.random() < .2 \
        else f"C-{n:03d}"


def cells(rng: random.Random, kind: str, rows: int, mixed: bool, ids: list) -> list:
    """One column's cells. The shapes a real one has: an id, another table's
    ids (`ids`, shared by the database), a few values many times, nothing at
    all."""
    shape = rng.choice(("null", "unique", "ids", "ids", "ids", "few", "one"))
    if shape == "null" or kind == "BLOB" and rng.random() < .5:
        return [None] * rows
    if shape == "unique" and rows <= len(ids):
        ns = rng.sample(ids, rows)
    else:
        some = ids[:{"ids": rng.choice((10, 25, len(ids))), "few": 4, "one": 1}.get(
            shape, len(ids))]
        ns = [rng.choice(some) for _ in range(rows)]
    made = {
        "INTEGER": lambda n: n,
        "VARCHAR(30)": lambda n: text(rng, n),
        "VARCHAR(31)": lambda n: text(rng, n),           # another collation
        "VARCHAR(20)": lambda n: str(n) if rng.random() < .9 else f"0{n}",
        "DECIMAL(10,2)": lambda n: n + rng.choice((0, 0, .25)),
        "DECIMAL(12,0)": lambda n: n,
        "DOUBLE": lambda n: n / 4,
        "DATE": lambda n: str(date(2024, 1, 1) + timedelta(days=n % 900)),
        "DATETIME": lambda n: str(datetime(2024, 1, 1, 10) + timedelta(hours=n)),
        "BLOB": lambda n: bytes([n % 256]),
    }[kind]
    out = [made(n) for n in ns]
    holes = rng.choice((0, 0, 0, .1, .6))
    out = [None if rng.random() < holes else v for v in out]
    if mixed and rng.random() < .15:     # SQLite takes any cell in any column
        out = [rng.choice((v, "n/a", -7, 2.5, "", "007")) if rng.random() < .1 else v
               for v in out]
    return out


KINDS = ("INTEGER", "INTEGER", "INTEGER", "VARCHAR(30)", "VARCHAR(31)", "VARCHAR(20)",
         "DECIMAL(10,2)", "DECIMAL(12,0)", "DOUBLE", "DATE", "DATETIME", "BLOB")


def tables(seed: int, mixed: bool) -> dict:
    """{table: ([(column, type)], rows)}. VARCHAR(31) is for the caller to
    give another collation than the rest."""
    rng = random.Random(seed)
    step, start = rng.choice(((1, 1), (17, 1000), (17, 1000)))
    ids = [start + step * i for i in range(70)]
    out: dict = {}
    for table in rng.sample(TABLES, rng.randint(2, 4)):
        rows = rng.choice(SIZES)
        cols = [("id", "INTEGER")] if rng.random() < .7 else []
        cols += [(n, rng.choice(KINDS)) for n in (
            *rng.sample(NAMES, rng.randint(2, 6)),
            *rng.sample(("customer_id", "customer_code", "order_id"), 2))]
        data = [ids[:rows] if n == "id" else cells(rng, k, rows, mixed, ids)
                for n, k in cols]
        out[table] = (cols, list(zip(*data)))
        if rng.random() < .3 and "archive" not in out:      # a near-copy
            out["archive"] = (cols, out[table][1][:rows - rows // 3])
    return out


def changes(seed: int, made: dict, q) -> list[str]:
    """SQL that changes some of the tables, each to another number of rows."""
    rng, out = random.Random(-seed - 1), []
    for table, (cols, rows) in made.items():
        numbers = [n for n, (_c, kind) in enumerate(cols) if kind == "INTEGER"]
        if len(rows) < 2 or rng.random() < .4:
            continue
        if rng.random() < .5 and numbers:
            n = rng.choice(numbers)
            gone = [r[n] for r in rows if isinstance(r[n], int)]
            if gone:
                out.append(f"DELETE FROM {q(table)} WHERE {q(cols[n][0])} = "
                           f"{rng.choice(gone)}")
        if not out or q(table) not in out[-1]:
            out.append(f"INSERT INTO {q(table)} SELECT * FROM {q(table)} "
                       f"ORDER BY 1 LIMIT {rng.randint(1, 5)}")
        out.append(f"UPDATE {q(table)} SET {q(rng.choice(cols)[0])} = NULL "
                   f"WHERE {q(cols[-1][0])} IS NULL")
    return out


class Check:
    """`query(sql)` gives rows; `quote(name)` a quoted name; `exact(x)` an
    expression that keeps spellings apart."""

    def __init__(self, doc: dict, query, quote, exact) -> None:
        self.doc, self.query, self.q, self.exact = doc, query, quote, exact
        self.seen: dict[str, int] = {}

    def one(self, sql: str):
        return self.query(sql)[0][0]

    def name(self, table: str) -> str:
        """The table as a query writes it."""
        return self.q(table[len(self.doc["database"]) + 1:])

    def same(self, what: str, stored, real) -> None:
        self.seen[what] = self.seen.get(what, 0) + 1
        if isinstance(real, (Decimal, date, datetime)):
            real = str(real)
        assert stored == real and isinstance(stored, bool) == isinstance(real, bool), \
            f"{what}: stored {stored!r}, the database says {real!r}"

    def part(self, what: str, stored, some: int, whole: int) -> None:
        """A share, rounded: 1 only for all, 0 only for none."""
        self.seen[what] = self.seen.get(what, 0) + 1
        assert (stored == 1) == (some == whole) and (stored == 0) == (some == 0) \
            and abs(stored - some / whole) < .0006, f"{what}: {stored}, {some}/{whole}"

    def spread(self, what: str, stored: dict, counts: list[int]) -> None:
        """Rows per value, from how many rows each value has."""
        assert abs(stored["mean"] - sum(counts) / len(counts)) < .001, what
        self.same(what, stored["max"], max(counts))
        self.part(what, stored["repeated"], sum(c > 1 for c in counts), len(counts))

    def everything(self) -> None:
        for name, table in self.doc["tables"].items():
            self.table(name, table["measured"])
        for link in self.doc["links"]:
            self.link(link)
        for group in self.doc["groups"]:
            self.group(group)
        for copy in self.doc["near_copies"]:
            self.copy(copy)
            self.same("near-copy rows", copy["rows"], [
                self.one(f"SELECT COUNT(*) FROM {self.name(t)}") for t in copy["tables"]])
            if "key" in copy:
                cols = copy["key"]["columns"]
                ends = [(t, cols) for t in copy["tables"]]
                self.shares("near-copy key", copy["key"]["share"], *ends)

    def copy(self, copy: dict) -> None:
        a, b = ({(n.lower(), c["type"]) for n, c in self.doc["tables"][t]["declared"][
            "columns"].items()} for t in copy["tables"])
        self.part("columns in common", copy["contained"], len(a & b),
                  min(len(a), len(b)))
        assert abs(copy["score"] - len(a & b) / len(a | b)) < .001
        assert (copy["kind"] == "near-copy") == (copy["score"] >= .65)

    def table(self, name: str, got: dict) -> None:
        t = self.name(name)
        rows = self.one(f"SELECT COUNT(*) FROM {t}")
        self.same("rows", got["rows"], rows)
        for column, col in got["columns"].items():
            x = self.q(column)
            assert "not_measured" not in col, (name, column, col)
            self.same("nulls", col["nulls"],
                      self.one(f"SELECT COUNT(*) FROM {t} WHERE {x} IS NULL"))
            if "distinct" not in col:
                continue                           # bytes
            values = [v for (v,) in self.query(
                f"SELECT {x} FROM {t} WHERE {x} IS NOT NULL")]
            self.same("distinct", col["distinct"], self.one(
                f"SELECT COUNT(*) FROM (SELECT {x} FROM {t} WHERE {x} IS NOT NULL "
                f"GROUP BY {x}) g"))
            if "whole" in col:
                self.same("whole", col["whole"], bool(values) and all(
                    not isinstance(v, str) and v == int(v) for v in values))
            if "digits" in col:
                self.same("digits", col["digits"], bool(values) and all(
                    str(v).isdigit() for v in values))
                longest = self.query(f"SELECT LENGTH({x}) FROM {t} WHERE {x} IS NOT "
                                     f"NULL ORDER BY LENGTH({x}) DESC LIMIT 1")
                self.same("max_length", col["max_length"],
                          longest[0][0] if longest else 0)
            dated = self.doc["tables"][name]["declared"]["columns"][column][
                "native"].upper().startswith("DATE")
            assert dated or not {"min", "max"} & col.keys(), (name, column, col)
            if dated and values and "personal" not in col and all(re.match(r"\d{4}-\d\d-\d\d", str(v)) for v in values):
                assert {"min", "max"} <= col.keys(), (name, column, col)
            for edge, way in (("min", "ASC"), ("max", "DESC")):
                if edge in col:
                    self.same(edge, col[edge], self.one(
                        f"SELECT {x} FROM {t} WHERE {x} IS NOT NULL ORDER BY {x} "
                        f"{way} LIMIT 1"))
            if "values" in col:
                self.same("values", len(col["values"]), col["distinct"])
                real = {str(v) for v in values}
                self.same("values", {str(v) for v in col["values"]} <= real, True)
            lone = self.one(f"SELECT COUNT(*) FROM {t} WHERE {x} IS NOT NULL")
            if col.get("unique_where_filled"):
                self.same("unique where filled", lone, col["distinct"])
                assert [column] not in got["keys"] and 20 <= lone < rows
            elif col.get("whole") and 20 <= lone < rows:
                assert lone != col["distinct"]
        if rows < 20:
            assert got["keys"] == []
            return
        for key in got["keys"]:
            listed = ", ".join(map(self.q, key))
            holes = " OR ".join(f"{self.q(c)} IS NULL" for c in key)
            self.same("keys", self.one(f"SELECT COUNT(*) FROM {t} WHERE {holes}"), 0)
            self.same("keys", self.query(f"SELECT {listed} FROM {t} GROUP BY {listed} "
                                         "HAVING COUNT(*) > 1"), [])
        for column, col in got["columns"].items():      # and none is missing
            if col.get("whole") and [column] not in got["keys"]:
                x = self.q(column)
                assert self.one(f"SELECT COUNT(*) FROM {t} WHERE {x} IS NULL") or \
                    self.query(f"SELECT {x} FROM {t} GROUP BY {x} HAVING COUNT(*) > 1")

    def filled(self, cols) -> str:
        return " AND ".join(f"{self.q(c)} IS NOT NULL" for c in cols)

    def shares(self, what: str, stored: list, a: tuple, b: tuple) -> None:
        """How many distinct values of each side the other has. `a` goes
        first in the comparison, whose rules SQLite then takes."""
        (a_table, a_cols), (b_table, b_cols) = a, b
        same = " AND ".join(f"a.{self.q(c)} = b.{self.q(d)}"
                            for c, d in zip(a_cols, b_cols))
        for share, side, other, cols, table, away in (
                (stored[0], "a", "b", a_cols, a_table, b_table),
                (stored[1], "b", "a", b_cols, b_table, a_table)):
            listed = ", ".join(map(self.q, cols))
            base = (f"SELECT {listed} FROM {self.name(table)} {side} "
                    f"WHERE {self.filled(cols)}")
            met = f"{base} AND EXISTS (SELECT 1 FROM {self.name(away)} {other} WHERE {same})"
            self.part(what, share, *(self.one(
                f"SELECT COUNT(*) FROM ({sql} GROUP BY {listed}) g")
                for sql in (met, base)))

    def link(self, link: dict) -> None:
        if link["kind"] == "unique where filled":
            table, x = link["to"]["table"], self.q(link["to"]["columns"][0])
            assert self.one(f"SELECT COUNT(*) FROM {self.name(table)} "
                            f"WHERE {x} IS NULL")
            assert not self.query(f"SELECT {x} FROM {self.name(table)} WHERE {x} IS "
                                  f"NOT NULL GROUP BY {x} HAVING COUNT(*) > 1")
        ends = [(link[e]["table"], link[e]["columns"]) for e in ("from", "to")]
        if "measured" not in link:
            assert "not_measured" not in link, link
            return
        at = f"link {ends}"
        self.shares("link share", [link["measured"]["share"],
                                   link["measured"]["share_back"]], *ends)
        if "rows_per_value" not in link:
            assert not link["measured"]["share"], at
            return
        for n, e in enumerate(("from", "to")):
            (table, cols), (away, others) = ends[n], ends[1 - n]
            if link.get("counted_on_join"):
                # What a join gives: the rows here for each spelling there.
                # All rows of the join, over the rows there that repeat it.
                there = "ba"[n]
                met = self.by_spelling(
                    f"{self.name(ends[0][0])} a JOIN {self.name(ends[1][0])} b ON "
                    + " AND ".join(f"a.{self.q(c)} = b.{self.q(d)}"
                                   for c, d in zip(ends[0][1], ends[1][1])),
                    [f"{there}.{self.q(d)}" for d in others])
                own = self.by_spelling(self.name(away), list(map(self.q, others)))
                counts = [c // own[k] for k, c in met.items()]
                what = "rows per value on the join"
            else:
                # Only the values in both: no join repeats a row for the rest.
                same = " AND ".join(f"a.{self.q(c)} = b.{self.q(d)}"
                                    for c, d in zip(ends[0][1], ends[1][1]))
                every = (f"SELECT COUNT(*) FROM {self.name(table)} {'ab'[n]} WHERE "
                         f"{self.filled(cols)}{{}} GROUP BY {', '.join(map(self.q, cols))}")
                counts = [c for (c,) in self.query(every.format(
                    f" AND EXISTS (SELECT 1 FROM {self.name(away)} {'ba'[n]} WHERE {same})"))]
                what = "rows per value"
                of_all = [c for (c,) in self.query(every.format(""))]
                for unlike, how in (
                        (max(of_all) > max(counts), "most rows are a value's in one table only"),
                        (max(of_all) > max(counts) == 1, "only values in one table repeat"),
                        (sum(of_all) * len(counts) < sum(counts) * len(of_all),
                         "fewer rows per value over all")):
                    self.seen[how] = self.seen.get(how, 0) + unlike
            self.spread(what, link["rows_per_value"][e], counts)

    def by_spelling(self, source: str, columns: list[str]) -> dict:
        kept = ", ".join(map(self.exact, columns))
        return {tuple(k): c for c, *k in self.query(
            f"SELECT COUNT(*), {kept} FROM {source} GROUP BY {kept}")}

    def group(self, group: dict) -> None:
        first, *rest = [(m["table"], [m["column"]]) for m in group["columns"]]
        for m in group["columns"]:
            x, t = self.q(m["column"]), self.name(m["table"])
            counts = [c for (c,) in self.query(
                f"SELECT COUNT(*) FROM {t} WHERE {x} IS NOT NULL GROUP BY {x}")]
            self.same("group", group["distinct"], len(counts))
            self.spread("group", m["rows_per_value"], counts)
        for n, other in enumerate(rest):      # any two, not only with the first
            for one in (first, *rest[:n]):
                self.shares("group", [1, 1], one, other)
        texts = {self.doc["tables"][m["table"]]["declared"]["columns"][m["column"]][
            "type"] == "string" for m in group["columns"]}
        spelled = [set(self.by_spelling(
            f"{self.name(m['table'])} WHERE {self.q(m['column'])} IS NOT NULL",
            [self.q(m["column"])])) for m in group["columns"]] if True in texts else []
        self.same("spelled alike", group["same_spelling"],
                  all(s == spelled[0] for s in spelled))


def values_off_and_on(root, seed: int, run, monkeypatch, steps: int = 14) -> dict:
    """Random runs of `init --measure` with every way to turn values on and
    off, two of them at a time, against one rule: after a run, the folder
    holds a column's values only when the config, the choice for the database
    and every mark allow it; and until then the store shows none while the
    config says no. `run(*argv)` gives (exit code, stdout, stderr)."""
    from truequery import facts as F, measure as M, settings
    rng = random.Random(seed)
    root.mkdir(exist_ok=True)
    (root / "contracts").mkdir()
    (root / "DATA.md").write_text(
        "```tq-config\nconnections:\n  shop: {kind: sqlite, path: s.db}\n```\n",
        encoding="utf-8")
    columns = {f"{t}.{c}": f"zz{t}{c}zz" for t in ("pets", "cars", "toys")
               for c in ("hue", "mood", "size")}
    con = sqlite3.connect(root / "s.db")
    for t in ("pets", "cars", "toys"):
        con.execute(f"CREATE TABLE {t} (id INTEGER, hue TEXT, mood TEXT, size TEXT)")
        con.executemany(f"INSERT INTO {t} VALUES (?, ?, ?, ?)", [
            (i, *(f"{columns[f'{t}.{c}']}{i % n}" for c, n in (
                ("hue", 3), ("mood", 5), ("size", 2)))) for i in range(40)])
    con.commit()
    con.close()
    config = settings.user_config_path()
    os.makedirs(os.path.dirname(config), exist_ok=True)
    monkeypatch.chdir(root)
    allowed, chosen, marked, now, seen = True, True, set(), set(), {
        "runs": 0, "with": 0, "without": 0}

    def stored() -> str:
        found = ""
        for at, _dirs, names in os.walk(os.path.dirname(F._root())):
            for name in names:
                with open(os.path.join(at, name), encoding="utf-8") as handle:
                    found += handle.read()
        return found
    for _ in range(steps):
        step = rng.random()
        if step < .35:                                  # the config
            text, allowed = rng.choice((
                ("facts_values: false\n", False), ("facts_values: [\n", False),
                ("facts_values: nope\n", False), ("facts_values: true\n", True),
                ("rules: {}\n", True), (None, True)))
            if text is None:
                if os.path.exists(config):
                    os.unlink(config)
            else:
                with open(config, "w", encoding="utf-8") as handle:
                    handle.write(text)
        elif step < .55:                                # a mark, or one less
            now = set(rng.sample(sorted(columns), rng.randrange(4)))
            for old in (root / "contracts").glob("m*.yaml"):
                old.unlink()
            for i, name in enumerate(sorted(now)):
                t, c = name.split(".")
                (root / f"contracts/m{i}.yaml").write_text(rng.choice((
                    f"table: {t}\ngrain: g\nkeys: [id]\npii: {c}\n",
                    f"table: main.{t}\npii: {{{c}: hash}}\n",          # not valid
                    f"version: 2\nlocation: {{relation: {t}}}\n"
                    f"colums: {{{c}: {{tags: [pii]}}}}\n",
                )), encoding="utf-8")
        flags = rng.choice(([], [], [], ["--no-values"], ["--values"], ["--fresh"]))
        stop = rng.random() < .25
        real, left = M.measure_table, [rng.randrange(3)]

        def cut(*a, **kw):
            left[0] -= 1
            if left[0] < 0:
                raise M.Stopped("stopped by the test")
            return real(*a, **kw)
        before = stored()
        if stop:
            monkeypatch.setattr(M, "measure_table", cut)
        code, out, err = run("init", "--from-db", "shop", "--measure", *flags)
        monkeypatch.setattr(M, "measure_table", real)
        refused = flags == ["--values"] and not allowed
        at = f"seed {seed}: {flags}, config {allowed}, choice {chosen}, {sorted(now)}"
        assert (code == 2) if refused else code in (0, 2), (at, err)
        if refused:
            assert stored() == before, at
        else:
            chosen = flags == ["--values"] or chosen and flags != ["--no-values"]
            marked |= now                               # a mark stays
            text = stored()
            for name, value in columns.items():
                if not allowed or not chosen or name in marked:
                    assert value not in text, (at, name)
                elif code == 0:
                    assert value in text, (at, name)
            seen["runs"] += 1
            seen["with" if allowed and chosen else "without"] += 1
        _code, status, told = run("facts", "status")
        told += out + err + status          # (a temp folder's name can hold "zz")
        assert not any(v in told for v in columns.values()), at
        if not allowed:
            for store in F.stores():
                told = repr([store.facts(), store.pieces()])
                assert not any(v in told for v in columns.values()), at
    return seen
