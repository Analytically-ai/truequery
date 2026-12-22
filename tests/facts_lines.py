"""Small random SQLite databases, and a check of every number that `facts`
prints about candidates (tables that may hold the same thing, pairs that are
no link, columns of one name), and of what a join repeats, against SQL of
its own."""

from __future__ import annotations

import random
import re

THINGS = ("order", "client", "batch", "parcel", "vendor")


def tables(seed: int) -> dict:
    """{table: (its columns, its rows)}: ids in common in part, in texts that
    differ by case or only in the middle, negative numbers, digits as text."""
    rng = random.Random(seed)

    def pool(thing: str) -> tuple[str, list]:
        kind, n = rng.choice(("number", "signed", "text", "middle", "digits")), \
            rng.randrange(8, 260)
        some = rng.sample(range(10 ** 6), n)
        return ("INTEGER" if kind in ("number", "signed") else "TEXT"), [
            {"number": i, "signed": i if i % 2 else -i, "text": f"{thing[0]}{i:06d}",
             "middle": f"{thing.upper()}{i:06d}-MAIN-SITE", "digits": f"{i:06d}"}[kind]
            for i in some]

    def other(value, kind: str):
        """Nearly the same value: with one hash, or one spelling apart."""
        if kind == "INTEGER":
            return -value
        if value.isdigit():
            return str(int(value))
        return value.swapcase() if rng.random() < 0.5 else \
            re.sub(r"\d{6}", lambda m: f"{int(m[0]) * 7 % 10 ** 6:06d}", value)
    pools = {thing: pool(thing) for thing in THINGS}
    out: dict[str, tuple] = {}
    family = rng.choice(THINGS) if rng.random() < 0.3 else None     # many look alike
    for n in range(rng.randrange(6, 10) if family else rng.randrange(4, 9)):
        thing = family or rng.choice(THINGS)
        name = rng.choice((f"{thing}s", f"{thing}_log", f"stg_{thing}s", f"Old_{thing}s"))
        if name.lower() in {t.lower() for t in out}:
            name += str(n)
        rows = rng.choice((0, 1, 6, 40, 180, 400))
        columns, cells = [], []
        for at, of in enumerate([thing, *rng.sample(THINGS, rng.randrange(1, 4))]):
            if at and of == thing:
                continue
            kind, values = pools[of]
            some = rng.sample(values, max(2, int(len(values) * rng.choice((0.2, 0.6, 1)))))
            twist = rng.choice((0, 0, 0.5, 1))
            some = [other(v, kind) if rng.random() < twist else v for v in some]
            if at == 0 and rng.random() < 0.8:
                rows = min(rows, len(some))
                cells.append(some[:rows])
            else:
                hot = rng.choices(some, k=3)
                cells.append([None if rng.random() < 0.05 else rng.choice(
                    hot if rng.random() < 0.3 else some) for _ in range(rows)])
            column = f"{of}_{rng.choice(('id', 'id', 'no', 'ref'))}"
            columns.append(f"{column.upper() if rng.random() < 0.1 else column} {kind}"
                           + (" COLLATE NOCASE" if kind == "TEXT" and rng.random() < 0.2
                              else ""))
        year, first = rng.randrange(2019, 2025), rng.randrange(4)
        more = {"status TEXT": lambda i: ("open", "paid", "Paid", "void")[rng.randrange(4)],
                "region TEXT COLLATE NOCASE": lambda i: ("North", "north", "south")[
                    rng.randrange(first % 3, 3)],
                "seen_on DATE": lambda i: f"{year}-0{1 + i % 9}-{10 + i % 18}",
                "level INTEGER": lambda i: first + i % 5, "note TEXT": lambda i: None,
                "amount REAL": lambda i: rng.randrange(10 ** 4) / 8}
        for column in rng.sample(sorted(more), rng.randrange(1, 6)):
            columns.append(column)
            cells.append([more[column](i) for i in range(rows)])
        out[name] = (", ".join(columns), list(zip(*cells)) if rows else [])
    # Two lists of one thing without a name in common: the values say so.
    n, text = rng.randrange(40, 200), "ABCDEFGH"
    people = [(10 ** 6 + i * 7919, f"N{i * 7907 % 10007:05d}{text[i % 8]}",
               i * 104729 % 999983) for i in range(n)]
    for name, names, at in (("members", ("nr", "label", "former"), 0),
                            ("roster", ("tag", "caption", "was"), rng.randrange(n))):
        out[name] = (", ".join(f"{c} {k}" for c, k in zip(names, ("INTEGER", "TEXT", "INTEGER")))
                     + f", {name}_x REAL, {name}_y REAL",
                     [(*(p if i >= at else (-p[0], p[1].lower(), -p[2] - 1)), i / 7, i / 9)
                      for i, p in enumerate(people)])
    return out | codes(rng)


def codes(rng: random.Random) -> dict:
    """Codes that are two texts, and one value in a column of another type or
    text rule; and one or two tables that hold the same codes, some of them in
    another spelling where their column calls the two equal."""
    form = rng.choice(("zeros", "case", "case", "case", "spaces"))
    some = rng.sample(range(1000, 9999), rng.choice((12, 60, 90)))
    base = [str(i) if form == "zeros" else f"ab{i}x" for i in some]

    def twin(code: str) -> str:
        return {"zeros": f"0{code}", "case": f"{code[:-1]}X", "spaces": f"{code} "}[form]
    loose = {"zeros": "INTEGER", "case": "TEXT COLLATE NOCASE", "spaces": "TEXT COLLATE RTRIM"}[
        form]
    two = base + [twin(c) for c in base if rng.random() < rng.choice((0.1, 1))]
    # Which side tells the two apart: the tables that list the codes, or the one
    # that uses them. One more rule, and neither does.
    lists, uses = rng.choice((("TEXT", loose), ("TEXT", loose), (loose, "TEXT"),
                              (loose, "TEXT"), ("TEXT", "TEXT"), (loose, loose)))
    listed = two if lists == "TEXT" else base
    cast = int if form == "zeros" else str
    out = {}

    def respelled(codes: list[str], rule: str) -> list[str]:
        """Not the first and the last: those decide what is compared."""
        ends, part = (min(codes), max(codes)), rng.choice((0, 0.05, 0.5, 0.5))
        return [twin(c) if " COLLATE " in rule and c not in ends and rng.random() < part
                else c for c in codes]
    for name, per in (("bins", 1), ("bin_costs", rng.choice((1, 1, 1, 3))), ("bin_notes", 1)):
        if name != "bin_notes" or rng.random() < 0.5:
            # A second column of the same codes, in other rows.
            both = name == "bin_notes" and rng.random() < 0.5
            rows = [(cast(c) if lists == "INTEGER" else c, i / 7, *(
                [cast(d) if lists == "INTEGER" else d] if both else []))
                    for i, (c, d) in enumerate(zip(respelled(listed, lists) * per,
                                                   respelled(listed, lists)[::-1] * per))]
            rng.shuffle(rows)
            out[name] = (f"bin_no {lists}, {name}_x REAL" + f", old_bin {lists}" * both, rows)
    of = rng.sample(two, rng.choice((len(two), len(two) // 2)))
    often = rng.choice((0, 150, 300))          # 0: each of them once
    if not often and uses != "TEXT":
        of = list({c.strip().lower().lstrip("0"): c for c in of}.values())
    out["picks"] = (f"pick INTEGER PRIMARY KEY, bin_no {uses}, qty INTEGER", [
        (i, cast(c) if uses == "INTEGER" else c, i % 37) for i, c in enumerate(
            rng.choices(of, k=often) if often else of)])
    if not often:                              # the same ones again, once each too
        again = [c for _, c, _ in reversed(out["picks"][1])]
        out["hauls"] = (f"bin_no {uses}, km REAL", [
            (c, i / 3) for i, c in enumerate(respelled(again, uses))])
    return out


def spellings(seed: int) -> dict:
    """Three to five tables with codes of one list, each with a text rule of
    its own, all of the codes or some, once or often, and some of them written
    in another way (not the first and the last)."""
    rng = random.Random(seed)
    codes = [f"{'Ab' if i else 'AB'}-{n:05d}" for i, n in enumerate(
        sorted(rng.sample(range(10 ** 5), 60)))]
    rules = rng.choice((("", "NOCASE"), ("", "NOCASE"), ("", "RTRIM"), ("", "NOCASE", "RTRIM")))
    other = (lambda c: f"{c} ") if rules[1] == "RTRIM" else str.upper
    out = {}
    for name in rng.sample(("stock", "prices", "moves", "counts", "labels"), rng.randrange(3, 6)):
        rule, odd = rng.choice(rules), rng.choice((0, 0.05, 0.5))
        mine = [c if not 0 < i < 59 or rng.random() >= odd else other(c)
                for i, c in enumerate(codes)]
        if not rule and rng.random() < 0.3:          # in both spellings
            mine = list(dict.fromkeys(mine + codes))
        mine = mine if rng.random() < 0.75 else [mine[0], *rng.sample(mine[1:], 40)]
        rows = [c for c in mine for _ in range(rng.choice((1, 1, 1, 3)))] \
            if rng.random() < 0.3 else mine
        rng.shuffle(rows)
        kind = f"TEXT{rule and ' COLLATE ' + rule}"
        two = rng.random() < 0.3                     # a second column of the same codes
        base = [c for c in dict.fromkeys(rows) if c in codes]
        again = [*base, *rng.choices(base, k=len(rows) - len(base))]
        again = [other(c) if 0 < codes.index(c) < 59 and rng.random() < odd else c
                 for c in again]
        if two and rng.random() < 0.5:               # once here, repeated there
            rows = [c if c not in rows[:i] else None for i, c in enumerate(rows)]
        out[name] = (f"code {kind}, {name}_x REAL" + f", old_code {kind}" * two, [
            (c, i / 7, d)[:2 + two] for i, (c, d) in enumerate(zip(rows, again))])
    return out


class Checker:
    """Reads the answers of `ask(question, name, ...)` on one database.
    `wrong`: what SQL doesn't confirm; `seen`: how many of each were read."""

    def __init__(self, con, schema: dict, ask) -> None:
        self.con, self.ask = con, ask
        self.columns = {t: [c.split()[0] for c in cols.split(", ")]
                        for t, (cols, _) in schema.items()}
        self.rule = {f"{t}.{c.split()[0]}": c.split(" ", 1)[1]
                     for t, (cols, _) in schema.items() for c in cols.split(", ")}
        self.wrong: list[str] = []
        self.seen: dict[str, int] = {}

    def one(self, sql: str) -> tuple:
        return self.con.execute(sql).fetchone()

    def say(self, what: str, right: bool, *context) -> None:
        self.seen[what] = self.seen.get(what, 0) + 1
        if not right:
            self.wrong.append(f"{what}: {context}")

    def share(self, t: str, c: str, other: str, d: str, on: str = "") -> float | None:
        """Of t.c's different values, the share that a join finds."""
        on = on or f"{t}.{c} = {other}.{d}"
        n, = self.one(f"SELECT count(DISTINCT {c}) FROM {t}")
        met, = self.one(f"SELECT count(DISTINCT {t}.{c}) FROM {t} JOIN {other} ON {on}")
        return met / n if n else None

    @staticmethod
    def same(said: str, share: float | None) -> bool:
        """Three digits are printed; 0% and 100% only for none and all."""
        if share is None:
            return False
        got = float(said)
        return got == share * 100 if share in (0, 1) or got in (0, 100) else \
            abs(got - share * 100) <= max(0.1, share * 0.51)

    def has(self, t: str, name: str) -> str | None:
        return next((c for c in self.columns[t] if c.lower() == name.lower()), None)

    def all(self) -> "Checker":
        for t in self.columns:
            self.table(t)
            for other in self.columns:
                if other != t:
                    self.path(t, other)
        return self

    def table(self, t: str) -> None:
        out = self.ask("table", t)
        block = re.search(r"^May hold the same thing.*:\n((?:- .*\n)+)", out, re.M)
        for line in block[1].splitlines() if block else ():
            self.like(t, line)
        for line in out.splitlines():
            if "% of the values here match" in line:
                self.below(line, t)
            self.join_line(t, line)

    def join_line(self, t: str, line: str) -> None:
        """A join in the list of `table`: what it does to the rows here."""
        m = re.match(r"- ((\w+\.)?(\w+) = (\w+\.)?(\w+)): (one to one|one \w+ row for up to "
                     r"([\d,]+) rows here(?: \(([\d.,]+) on average)?|REPEATS the rows here: "
                     r"([\d.,]+) \w+ rows per value on average, ([\d,]+) at most|may REPEAT the "
                     r"rows here: at most ([\d,]+)|rows per value not measured)", line)
        if not m or bool(m[2]) == bool(m[4]):
            return
        other = (m[2] or m[4])[:-1]
        if other == t:
            return
        on = f"{m[2] or t + '.'}{m[3]} = {m[4] or t + '.'}{m[5]}"
        here, there = self.join(t, other, on)      # rows here for a value there, and back
        if here[1] is None:
            return
        numbers = [float(n.replace(",", "")) if n else None for n in m.groups()[6:]]
        up_to, mean, mean_there, most_there, at_most = numbers
        if m[6] == "one to one":
            right = here[1] == there[1] == 1
        elif up_to:
            right = there[1] == 1 and (here[1] == up_to and self.mean(
                mean, t, other, on, t) if mean else here[1] <= up_to)
        elif most_there:
            right = there[1] == most_there and self.mean(mean_there, t, other, on, other)
        else:
            right = not at_most or there[1] <= at_most
        self.say("not measured in the list" if m[6].endswith("measured") else "in the list",
                 right, t, line, here, there)

    @staticmethod
    def near(said: float, mean: float) -> bool:
        return abs(said - mean) <= max(mean * 0.006, 0.5 * (mean >= 10))

    def like(self, t: str, line: str) -> None:
        x, size, rest = re.fullmatch(r"- (\w+) \((.*?)\): (.*)", line).groups()
        rows, = self.one(f"SELECT count(*) FROM {x}")
        self.say("rows", size.startswith("EMPTY" if not rows else f"{rows:,} row"), line)
        key = re.search(r"one per (\w+)(?:$|,)", size)
        if key:
            n, = self.one(f"SELECT count(DISTINCT {key[1]}) FROM {x}")
            self.say("key", n == rows, line)
        mine, its = ({c.lower() for c in self.columns[n]} for n in (t, x))
        both, total = re.search(r"(\d+) of its (\d+) columns? here", rest).groups()
        self.say("columns here", (int(both), int(total)) == (len(mine & its), len(its)), line)
        short = re.search(r" here, not ([^;]*)", rest)
        lists = [("there", its - mine, short)] if short else [
            (where, only, re.search(rf"only {where}: ([^;]*)", rest))
            for where, only in (("there", its - mine), ("here", mine - its))]
        for where, only, said in lists:
            # With more than a few tables, what is only here isn't said.
            if said is None:
                self.say("only", not only or where == "here", line)
                continue
            names = re.sub(r" and \d+ more$|, \.\.\.$", "", said[1]).split(", ")
            more = re.search(r" and (\d+) more$", said[1])
            self.say("only", {n.lower() for n in names} <= only and (
                said[1].endswith("...") and len(only) > len(names)
                or len(only) == len(names) + int(more[1] if more else 0)), line)
        match = re.search(r"(\d+) match \(([\d.]+)%(?: or more)?\)(?:: ([^;]*))?", rest)
        if match:
            best = {c: max((max(self.share(t, c, x, d) or 0, self.share(x, d, t, c) or 0, self.share(
                t, c, x, d, f"{x}.{d} = {t}.{c}") or 0, self.share(
                x, d, t, c, f"{t}.{c} = {x}.{d}") or 0) for d in self.columns[x]), default=0)
                for c in self.columns[t]}
            least = float(match[2])
            enough = [c for c in best if best[c] * 100 >= least - 0.1]
            self.say("match", least >= 50 and len(enough) >= int(match[1]) and all(
                c in enough for c in re.sub(r" and \d+ more$", "", match[3] or "").split(", ")
                if c), line, best)
        for c, low, high, low2, high2 in re.findall(
                r"(\w+) '([\d-]+)' to '([\d-]+)' there, '([\d-]+)' to '([\d-]+)' here", rest):
            self.say("dates", [self.one(f"SELECT min({c}), max({c}) FROM {n}")
                               for n in (x, t)] == [(low, high), (low2, high2)]
                     and (low, high) != (low2, high2), line)
        values = re.search(r"; (\w+) ([^;:]+) only (there|here)$", rest)
        if not values:
            return
        c, said, last = values.groups()
        parts = [p for p in said.partition(" only there and ")[::2] if p]
        for part, where in zip(parts, ("there", "here") if len(parts) > 1 else (last,)):
            has, hasnt = (x, t) if where == "there" else (t, x)
            for v in re.sub(r" and \d+ more$", "", part).split(", "):
                if v.endswith("\u2026"):
                    continue                # a long text, cut short
                n, = self.one(f"SELECT count(*) FROM {has} WHERE {c} = {v}")
                m, = self.one(f"SELECT count(*) FROM {has} JOIN {hasnt} ON {has}.{c} = "
                              f"{hasnt}.{c} WHERE {has}.{c} = {v}")
                self.say("values", n > 0 and m == 0, line, v)

    def below(self, line: str, t: str = "") -> None:
        """`t`: the table that "here" stands for."""
        on, a, c, b, d, rest = re.fullmatch(
            r"- ((\w+)\.(\w+) = (\w+)\.(\w+)): (.*)", line).groups()
        if t == b:
            a, c, b, d = b, d, a, c
        one, two = re.match(r"([\d.]+)% of the values (?:here|in \w+) match, ([\d.]+)% of "
                            r"those (?:there|in \w+);", rest).groups()
        if not t and not rest[rest.index(" in "):].startswith(f" in {a} "):
            a, c, b, d = b, d, a, c
        shares = self.share(a, c, b, d, on), self.share(b, d, a, c, on)
        self.say("below", self.same(one, shares[0]) and self.same(two, shares[1]),
                 line, shares)
        needs = re.search(r"a link needs ([\d.]+)%", rest)
        self.say("bar", (min(shares) * 100 < float(needs[1])) if needs
                 else max(shares) >= 0.5, line, shares)
        for where, (u, e, w, g) in (("here" if t else f"in {a}", (a, c, b, d)),
                                    ("there" if t else f"in {b}", (b, d, a, c))):
            said = re.search(rf"(?:both:|,) ([\d.,]+) {where}(?: \(at most ([\d,]+)\))?(?=[,;])",
                             rest)
            if said is None:
                self.say("rows per value", "measured on" in rest, line)
                continue
            mean, most = self.one(
                f"SELECT avg(n), max(n) FROM (SELECT count(*) AS n FROM {u} JOIN (SELECT {g} "
                f"FROM {w} GROUP BY {g} COLLATE BINARY) {w} ON {on} "
                f"GROUP BY {w}.{g} COLLATE BINARY)")
            got = float(said[1].replace(",", "")), int((said[2] or "1").replace(",", ""))
            self.say("rows per value", abs(got[0] - mean) <= (0.006 if mean < 10 else 0.51)
                     and got[1] == most, line, where, mean, most)

    def join(self, a: str, b: str, on: str, by: str = " COLLATE BINARY") -> tuple:
        """(how many rows of `a` a value of `b` meets on average, the most),
        and the same of `b`, from the join."""
        def rows(of: str, per: str) -> tuple[float, int]:
            """How many rows of `of` a value of `per` in the join meets."""
            [column] = [end.split(".")[1] for end in on.split(" = ") if end.startswith(f"{per}.")]
            return self.one(
                f"SELECT avg(n), max(n) FROM (SELECT count(DISTINCT {of}.rowid) AS n FROM "
                f"{on.split('.')[0]} JOIN {on.split(' = ')[1].split('.')[0]} ON {on} "
                f"GROUP BY {per}.{column}{by})")
        return rows(a, b), rows(b, a)

    def mean(self, said: float, a: str, b: str, on: str, of: str) -> bool:
        """The average over the spellings or, where both columns compare by one
        rule, over the values: `a` and `A` are one then."""
        return any(self.near(said, dict(zip((a, b), self.join(a, b, on, by)))[of][0])
                   for by in (" COLLATE BINARY", *[""] * (
                       len({self.rule[end] for end in on.split(" = ")}) == 1)))

    def repeats(self, a: str, b: str, on: str, said: str) -> None:
        """What one join does to the rows of both sides."""
        truth = dict(zip((a, b), self.join(a, b, on)))
        if truth[a][1] is None:         # nothing meets: no number may say it does
            self.say("no rows", "returns no rows" in said or "the two weren't compared" in said,
                     on, said)
            return
        if "may tell spellings apart" in said:
            # Two columns of one text rule can't: then the numbers are given.
            self.say("spellings", len({self.rule[end] for end in on.split(" = ")}) > 1 and
                     "weren't measured" in said and "%" not in said, on, said)
        once = [t for t in (a, b) if re.search(rf"\b{t} rows aren't", said) or
                "One to one" in said]
        for t in once:
            other, = {a, b} - {t}
            self.say("not repeated", truth[other][1] == 1, on, said, truth)
        sure = "are REPEATED" in said or "sides are repeated" in said
        # These are whole numbers and texts, and the facts have the rules of both.
        self.say("text rule", "which wasn't checked" not in said, on, said)
        for mean, of, most in re.findall(
                r"([\d.,]+) (\w+) rows per value on average, ([\d,]+) at most", said):
            top = truth[of][1]
            # Of both sides, one can be counted and the other a bound.
            self.say("repeated", (sure or "BOTH sides may be" in said) and
                     top == int(most.replace(",", "")) and
                     self.mean(float(mean.replace(",", "")), a, b, on, of), on, said, truth)
        for most, of in re.findall(r"at most ([\d,]+) (\w+) rows per value", said):
            self.say("at most", not sure and truth[of][1] <= int(most.replace(",", "")),
                     on, said, truth)

    def sums(self, names: list, ons: list, said: str, better: bool = False) -> None:
        """Which rows come out once each over all of a path. `better`: the
        answer's first line says that this one doesn't repeat both sides."""
        once = re.search(r"So only (.*?) rows still come out once each", said)
        if not once and not better:
            return
        joined = f"{names[0]} " + " ".join(f"JOIN {t} ON {on}" for t, on in zip(names[1:], ons))
        most = {t: self.one(f"SELECT coalesce(max(n), 0) FROM (SELECT count(*) AS n FROM "
                            f"{joined} GROUP BY {t}.rowid)")[0] for t in names}
        for t in once[1].split(" and ") if once else ():
            self.say("come out once" + " over a path" * (len(names) > 2), most[t] <= 1,
                     names, ons, said, most)
        if better:
            self.say("a better path", min(most.values()) <= 1, names, ons, said, most)

    def path(self, a: str, b: str) -> None:
        out = self.ask("path", a, b)
        lines = out.splitlines()
        for line in lines:
            if re.match(r"- .*% of the values in \w+ match", line):
                self.below(line)
        for on, x, y, said in re.findall(
                r"^\d+\. (\w+\.\w+ = \w+\.\w+( AND )?)(.*)\n((?:   .+\n)+)", out, re.M):
            if not x and not y:
                self.repeats(a, b, on, said)
                self.sums([a, b], [on], said)
                more = re.search(r"The same goes for (.*?)(?: and \d+ more)?\. ", said)
                for other in more[1].split(", ") if more else ():
                    self.seen["the same goes for"] = self.seen.get("the same goes for", 0) + 1
                    self.repeats(a, b, other, said)
        first = re.search(r"A path through (.*) doesn't: see below", out)
        for n, (said, block) in enumerate(re.findall(
                r"^\d+\. (\w+(?: -> \w+)+)\n((?:   .+\n)+)", out, re.M)):
            names, ons = said.split(" -> "), re.findall(r"JOIN \w+ ON (.*)", block)
            for (x, y), on, step in zip(zip(names, names[1:]), ons, re.split(
                    r"\n? +Step \d+: ", block)[1:]):
                if " AND " not in on:
                    self.repeats(x, y, on, step.split("\n   So ")[0])
            self.sums(names, ons, block, first and n == 0)
        for line in (x for x in lines if x.startswith("Same name in both")):
            rest = "\n".join(x for x in lines if x != line)
            known = re.search(rf"share of the values in {a} that {b} has: ([^;]*?)(?:;|\.$)", line)
            unknown, never, empty = (re.search(rf"{why}: ([^;]*?)(?:;|\.$)", line) for why in (
                "share not known", "never compared", "empty in one of them"))
            for item in known[1].split(", ") if known else ():
                name, one, two = re.fullmatch(
                    r"(\w+) ([\d.]+)%(?: \(([\d.]+)% the other way\))?", item).groups()
                c, d = self.has(a, name), self.has(b, name)
                for on in (f"{a}.{c} = {b}.{d}", f"{b}.{d} = {a}.{c}"):
                    self.say("same name", self.same(one, self.share(a, c, b, d, on)) and (
                        two is None or self.same(two, self.share(b, d, a, c, on))), line, on)
            shares, rest_of, never, empty = (m[1].split(", ") if m else [] for m in (
                known, unknown, never, empty))
            for name in [*shares, *rest_of, *never, *empty]:
                none = 0 in [self.one(f"SELECT count({self.has(t, name.split()[0])}) FROM {t}")[0]
                             for t in (a, b)]
                self.say("empty", none == (name in empty), line)
            rest_of += never
            self.seen["not known"] = self.seen.get("not known", 0) + len(rest_of)
            for name in [*(i.split()[0] for i in shares), *rest_of]:
                c, d = self.has(a, name), self.has(b, name)
                listed = re.search(
                    rf"\b{a}\.{c} = {b}\.{d}\b|\b{b}\.{d} = {a}\.{c}\b|"
                    rf"^  {c}: [\d.]+% of the values here", rest, re.M)
                self.say("not listed above", not listed, line)
