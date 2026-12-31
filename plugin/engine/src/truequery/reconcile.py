"""`truequery verify --reconcile <left> <right>` (0.3): compare two queries
or tables on one connection, inside the database.

Each side is a `.sql` file in the project or a relation name
(`schema.table`). Every query goes through the read-only gate and the
`verify_query` caps (the time cap is shared by all of them), and on
Postgres they share one read-only transaction (the caller opens it).

What it compares: the row counts; with keys, the distinct keys on each
side and how many are on one side only (counted with EXCEPT in the
database, never by pulling rows); with measures, each measure's total.
One finding, `result/row-reconciliation`:
- `--expect equal|subset` declared: `fail` (severity error) when it
  doesn't hold, `pass` when it does, `not_verified` when a part needed to
  decide it couldn't run;
- no expectation: status `info`, a summary only.

No data values leave this module except the measure totals (stdout and
`--json` only) and at most EXAMPLE_KEYS keys that exist on one side only,
never for a key column a contract marks `pii`. The evidence record keeps
counts, and whether each total matched, never the totals or keys.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from truequery.report import UNCOMMITTED as _UNCOMMITTED
from truequery import projectread as PR

RULE = "result/row-reconciliation"
EXPECTS = ("equal", "subset", "none")
EXAMPLE_KEYS = 5
_RELATION_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*){0,2}")
_COLUMN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass
class Side:
    label: str          # as given: a project-relative path or the relation
    sql: str            # one SELECT, no trailing semicolon
    is_file: bool


@dataclass
class Reconciliation:
    left: Side
    right: Side
    expect: str
    keys: list[str]
    measures: list[str]
    status: str = "info"                 # fail | pass | info | not_verified
    severity: str = "info"               # error when an expectation is declared
    why: str = ""                        # what didn't hold, or the verdict
    summary: str = ""                    # what was compared: counts, totals
    metrics: dict[str, Any] = field(default_factory=dict)
    totals: dict[str, list] = field(default_factory=dict)    # stdout/json only
    examples: dict[str, list] = field(default_factory=dict)  # stdout/json only
    examples_hidden: str | None = None
    not_checked: list[str] = field(default_factory=list)

    # ResultFinding-like, for report.result_found_line and friends.
    @property
    def rule(self) -> str:
        return RULE

    @property
    def target(self) -> str:
        return f"{self.left.label} vs {self.right.label}"


def parse_columns(text: str | None, what: str) -> list[str]:
    """`a,b` -> ["a", "b"]; raises ValueError on anything but plain names."""
    out = [c.strip() for c in (text or "").split(",") if c.strip()]
    for c in out:
        if not _COLUMN_RE.fullmatch(c):
            raise ValueError(f"--{what} takes plain column names, comma-separated "
                             f"(not {c!r})")
    if len({c.lower() for c in out}) != len(out):
        raise ValueError(f"--{what} names a column twice")
    return out


def is_relation(text: str) -> bool:
    return bool(_RELATION_RE.fullmatch(text))


def read_side(spec: str, root: str, dialect: str) -> Side:
    """A side from the command line. Raises ValueError with a plain reason."""
    from truequery import project as P
    from truequery.resultcheck import JINJA_MESSAGE, has_jinja
    if spec.lower().endswith(".sql"):
        path = spec if os.path.isabs(spec) else os.path.join(root, spec)
        real, real_root = os.path.realpath(path), os.path.realpath(root)
        if os.path.commonpath([real, real_root]) != real_root:
            raise ValueError(f"{spec} is outside the project")
        try:
            with PR.open_text(real) as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            raise ValueError(f"can't read {spec}") from None
        if has_jinja(text):
            raise ValueError(f"{spec}: {JINJA_MESSAGE}")
        sql = text.strip().rstrip(";").strip()
        if not sql:
            raise ValueError(f"{spec} is empty")
        return Side(P._rel(os.path.abspath(path), root), sql, True)
    if not is_relation(spec):
        raise ValueError(f"{spec!r} is neither a .sql file nor a table name "
                         "(schema.table)")
    from sqlglot import exp
    table = exp.to_table(spec, dialect=dialect)
    return Side(spec, f"SELECT * FROM {table.sql(dialect=dialect)}", False)


def _wrap(side: Side, alias: str) -> str:
    # The newline: a side that ends in a `-- comment` can't hide the `)`.
    return f"({side.sql}\n) AS {alias}"


def _not_null(keys, alias=None) -> str:
    pre = f"{alias}." if alias else ""
    return " AND ".join(f"{pre}{k} IS NOT NULL" for k in keys)


def _only_sql(a: Side, b: Side, keys, *, examples: bool) -> str:
    cols = ", ".join(keys)
    diff = (f"SELECT {cols} FROM {_wrap(a, '_tq_a')} WHERE {_not_null(keys)} "
            f"EXCEPT SELECT {cols} FROM {_wrap(b, '_tq_b')} WHERE {_not_null(keys)}")
    if examples:
        order = ", ".join(str(i + 1) for i in range(len(keys)))
        return f"SELECT {cols} FROM ({diff}) AS _tq_x ORDER BY {order} LIMIT {EXAMPLE_KEYS}"
    return f"SELECT COUNT(*) AS only_keys FROM ({diff}) AS _tq_x"


def same_total(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, Decimal)) and isinstance(b, (int, Decimal)) \
            and not isinstance(a, bool) and not isinstance(b, bool):
        return Decimal(a) == Decimal(b)
    try:
        return math.isclose(float(a), float(b), rel_tol=1e-9)
    except (TypeError, ValueError):
        return False


def _total_text(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    if isinstance(value, Decimal):
        return f"{value:,f}"
    if isinstance(value, float):
        return f"{value:,.6g}" if abs(value) >= 1e15 else f"{value:,.6f}".rstrip("0").rstrip(".")
    return str(value)


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def run(runner, left: Side, right: Side, *, keys, measures, expect,
        pii_keys: bool | str, only=("left", "right"),
        distinct: bool = True, left_columns=None) -> Reconciliation:
    """The comparison. `runner` is resultcheck.Runner (gate, caps). Raises
    RuntimeError(reason) when not even the row counts could be read.
    `only`: which sides' one-sided keys to count (a declared subset needs
    one direction only); `distinct`: whether to count each side's distinct
    keys (the summary's; a declared subset doesn't need them);
    `left_columns`: the left side's columns when already known (no query)."""
    rec = Reconciliation(left, right, expect, list(keys), list(measures))
    rec.severity = "info" if expect == "none" else "error"
    m = rec.metrics
    m.update({"expect": expect, "keys": list(keys), "measures": list(measures)})
    # 1. Each side's columns (no rows), so a missing name gets a plain answer.
    for tag, side in (("left", left), ("right", right)):
        if tag == "left" and left_columns is not None:
            names = list(left_columns)
        else:
            res, why = runner.run(f"SELECT * FROM {_wrap(side, '_tq_s')} LIMIT 0",
                                  f"{RULE}: {tag} columns")
            if res is None:
                raise RuntimeError(f"the {tag} side couldn't run: {why}")
            names = list(res.columns)
        have = {str(c).lower() for c in names}
        missing = [c for c in [*keys, *measures] if c.lower() not in have]
        if missing:
            raise ValueError(f"the {tag} side ({side.label}) has no column "
                             f"{', '.join(missing)} (it has "
                             f"{', '.join(str(c) for c in names)})")
    # 2. Row counts, NULL keys and totals: one query per side.
    for tag, side in (("left", left), ("right", right)):
        cols = ["COUNT(*) AS n"]
        if keys:
            cols.append(f"SUM(CASE WHEN {_not_null(keys)} THEN 0 ELSE 1 END) "
                        "AS null_keys")
        cols += [f"SUM({c}) AS _tq_m{i}" for i, c in enumerate(measures)]
        res, why = runner.run(f"SELECT {', '.join(cols)} FROM {_wrap(side, '_tq_s')}",
                              f"{RULE}: {tag} counts")
        if res is None or not res.rows:
            raise RuntimeError(f"the {tag} side couldn't be counted: {why}")
        row = res.rows[0]
        m[f"{tag}_rows"] = int(row[0] or 0)
        at = 1
        if keys:
            m[f"{tag}_null_keys"] = int(row[1] or 0)
            at = 2
        for i, c in enumerate(measures):
            rec.totals.setdefault(c, [None, None])[0 if tag == "left" else 1] = row[at + i]
    # 3. Keys: distinct on each side, and on one side only.
    key_parts_ok = True
    if keys:
        cols = ", ".join(keys)
        for tag, side in (("left", left), ("right", right)) if distinct else ():
            res, why = runner.run(
                f"SELECT COUNT(*) AS n FROM (SELECT DISTINCT {cols} FROM "
                f"{_wrap(side, '_tq_s')} WHERE {_not_null(keys)}) AS _tq_d",
                f"{RULE}: {tag} distinct keys")
            if res is None:
                rec.not_checked.append(f"distinct keys on the {tag}: {why}")
                key_parts_ok = False
            else:
                m[f"{tag}_keys"] = int(res.rows[0][0] or 0)
        for tag, a, b in (("left", left, right), ("right", right, left)):
            if tag not in only:
                continue
            res, why = runner.run(_only_sql(a, b, keys, examples=False),
                                  f"{RULE}: {tag}-only keys")
            if res is None:
                rec.not_checked.append(f"keys only on the {tag}: {why}")
                key_parts_ok = False
                continue
            n = int(res.rows[0][0] or 0)
            m[f"{tag}_only"] = n
            if n and not pii_keys:
                ex, _ = runner.run(_only_sql(a, b, keys, examples=True),
                                   f"{RULE}: {tag}-only examples")
                if ex is not None:
                    rec.examples[tag] = [list(r) for r in ex.rows[:EXAMPLE_KEYS]]
            elif n and pii_keys:
                rec.examples_hidden = "examples not shown: " + (
                    pii_keys if isinstance(pii_keys, str) else
                    "a key column is personal data (pii) in a contract, or "
                    "can't be told apart from one that is")
    else:
        rec.not_checked.append("key overlap: no --keys given, so only the row "
                               "counts" + (" and totals" if measures else "")
                               + " were compared")
    if measures:
        m["totals_equal"] = {c: same_total(*v) for c, v in rec.totals.items()}
    _verdict(rec, key_parts_ok)
    return rec


def _summary(rec: Reconciliation) -> str:
    m = rec.metrics
    parts = [f"{_plural(m['left_rows'], 'row')} on the left, "
             f"{m['right_rows']:,} on the right"]
    if rec.keys:
        k = ", ".join(rec.keys)
        bits = []
        for tag in ("left", "right"):
            if f"{tag}_only" in m:
                bits.append(f"{m[tag + '_only']:,} only on the {tag}")
        nulls = m.get("left_null_keys", 0) + m.get("right_null_keys", 0)
        if nulls:
            bits.append(f"{_plural(nulls, 'row')} with a NULL key left out")
        if bits:
            parts.append(f"keys ({k}): " + ", ".join(bits))
    for c, (a, b) in rec.totals.items():
        same = "the same" if same_total(a, b) else "they differ"
        parts.append(f"{c} total {_total_text(a)} on the left, {_total_text(b)} "
                     f"on the right ({same})")
    return "; ".join(parts)


def _verdict(rec: Reconciliation, key_parts_ok: bool) -> None:
    m = rec.metrics
    summary = rec.summary = _summary(rec)
    if rec.expect == "none":
        rec.status, rec.why = "info", summary
        return
    broken = []
    lr, rr = m["left_rows"], m["right_rows"]
    if rec.expect == "equal":
        if lr != rr:
            broken.append(f"the row counts differ ({lr:,} vs {rr:,})")
        if m.get("left_only"):
            broken.append(f"{_plural(m['left_only'], 'key')} only on the left")
        if m.get("right_only"):
            broken.append(f"{_plural(m['right_only'], 'key')} only on the right")
        differ = [c for c, ok in (m.get("totals_equal") or {}).items() if not ok]
        if differ:
            broken.append(f"the {', '.join(differ)} total"
                          f"{'s differ' if len(differ) > 1 else ' differs'}")
    else:  # subset: every left row's key is on the right
        if lr > rr:
            broken.append(f"the left has more rows than the right ({lr:,} vs {rr:,})")
        if m.get("left_only"):
            broken.append(f"{_plural(m['left_only'], 'key')} on the left "
                          f"{'is' if m['left_only'] == 1 else 'are'} not on the right")
    if broken:
        rec.status = "fail"
        rec.why = f"expected {rec.expect}, but " + "; ".join(broken)
    elif rec.keys and not key_parts_ok:
        rec.status = "not_verified"
        rec.why = (f"expected {rec.expect}: not decided, a key count "
                   "couldn't run")
    else:
        rec.status = "pass"
        rec.why = f"{rec.expect}, as expected"


def evidence_record(rec: Reconciliation, connection: str, dialect: str,
                    queries: list) -> dict:
    """Counts only: no totals, no keys."""
    return {"kind": "reconcile", "rule": RULE, "connection": connection,
            "dialect": dialect, "left": rec.left.label, "right": rec.right.label,
            "status": rec.status, "severity": rec.severity,
            "metrics": rec.metrics, "not_checked": rec.not_checked,
            "queries": queries}


def example_lines(rec: Reconciliation) -> list[str]:
    from truequery.resultcheck import _cell
    out = []
    for tag in ("left", "right"):
        rows = rec.examples.get(tag)
        if not rows:
            continue
        n = rec.metrics.get(f"{tag}_only", len(rows))
        shown = "; ".join(", ".join(_cell(v) for v in r) for r in rows)
        head = (f"first {len(rows)} of {n:,}" if n > len(rows) else
                _plural(n, "key"))
        out.append(f"Only on the {tag} ({', '.join(rec.keys)}; {head}): {shown}")
    if rec.examples_hidden:
        out.append(rec.examples_hidden)
    return out


def to_dict(rec: Reconciliation, *, with_values: bool = True) -> dict:
    out = {"rule": RULE, "left": rec.left.label, "right": rec.right.label,
           "expect": rec.expect, "status": rec.status, "severity": rec.severity,
           "why": rec.why, "summary": rec.summary, "metrics": rec.metrics, "not_checked": rec.not_checked}
    if with_values:
        out["totals"] = {c: [None if v is None else str(v) if isinstance(v, Decimal)
                             else v for v in pair] for c, pair in rec.totals.items()}
        out["examples"] = rec.examples
        if rec.examples_hidden:
            out["examples_hidden"] = rec.examples_hidden
    return out


# -- `reconciles_with` in a contract: owner-declared, no flag -------------------
# A `.sql` file named after a confirmed contract's dataset is compared with
# each `reconciles_with` entry of that contract (resultcheck.declared_reconciles).
# The file is always the left side here, `against` the right:
# - equal: same row count, no key on one side only, every total the same;
# - subset_of: no key of the file is missing from `against`;
# - superset_of: no key of `against` is missing from the file.
# For the two subset relations, totals are compared over the keys both
# sides have. Totals are exact unless the owner wrote a `tolerance`.
RELATIONS = ("equal", "subset_of", "superset_of")


def _decimal(value):
    """An exact Decimal for a number, None for anything else. A float is
    read as its shortest repr (`0.1`, not its binary expansion)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, float):
        return Decimal(repr(value)) if math.isfinite(value) else None
    return None


def declared_same(a, b, tolerance: dict | None = None) -> bool:
    """Two declared totals match: exactly, unless the owner wrote a
    tolerance (`abs`: the difference is at most that; `rel`: at most that
    share of the larger total; either one is enough)."""
    if a is None or b is None:
        return a is None and b is None
    da, db = _decimal(a), _decimal(b)
    if da is None or db is None:   # not both numbers: the same value only
        return type(a) is type(b) and a == b
    if da == db:
        return True
    if not tolerance:
        return False
    diff = abs(da - db)
    if "abs" in tolerance and diff <= Decimal(repr(tolerance["abs"])):
        return True
    return "rel" in tolerance and diff <= (
        Decimal(repr(tolerance["rel"])) * max(abs(da), abs(db)))


def _shared_totals_sql(a: Side, b: Side, keys, measures) -> str:
    """Each measure's total over the rows of `a` whose key `b` also has
    (joined to b's distinct keys, so no row of a repeats)."""
    cols = ", ".join(keys)
    on = " AND ".join(f"_tq_a.{k} = _tq_k.{k}" for k in keys)
    sums = ", ".join(f"SUM(_tq_a.{m}) AS _tq_m{i}" for i, m in enumerate(measures))
    return (f"SELECT COUNT(*) AS n, {sums} FROM {_wrap(a, '_tq_a')} "
            f"JOIN (SELECT DISTINCT {cols} FROM {_wrap(b, '_tq_b')} "
            f"WHERE {_not_null(keys)}) AS _tq_k ON {on}")


def _tolerance_text(tol: dict | None, comparable: bool = True) -> str:
    """How a total that differs was compared (said only on a failure).
    `comparable`: both totals are numbers. A NULL total isn't "more than"
    anything. With both bounds, a failure is over both: "and"."""
    if not comparable:
        return "one total is NULL or not a number"
    if not tol:
        return "compared exactly, no tolerance declared"
    bits = [f"{k} {tol[k]}" for k in ("abs", "rel") if k in tol]
    return "more than the declared tolerance, " + " and ".join(bits)


def _type_name(value) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "floating-point"
    if isinstance(value, Decimal):
        return "decimal"
    if isinstance(value, str):
        return "text"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "binary"
    return type(value).__name__


_CAST_TO = {"integer": "INTEGER", "text": "TEXT", "decimal": "NUMERIC",
            "floating-point": "DOUBLE PRECISION", "boolean": "BOOLEAN"}


def _first_key_sql(side: Side, keys) -> str:
    return (f"SELECT {', '.join(keys)} FROM {_wrap(side, '_tq_s')} "
            f"WHERE {_not_null(keys)} LIMIT 1")


def _only_as_text_sql(a: Side, b: Side, keys) -> str:
    """How many keys of `a` aren't in `b` when every key column is
    compared as text (a type mismatch shows as a lower count)."""
    cols = ", ".join(f"CAST({k} AS VARCHAR) AS {k}" for k in keys)
    return (f"SELECT COUNT(*) AS n FROM (SELECT {cols} FROM {_wrap(a, '_tq_a')} "
            f"WHERE {_not_null(keys)} EXCEPT SELECT {cols} FROM "
            f"{_wrap(b, '_tq_b')} WHERE {_not_null(keys)}) AS _tq_x")


def _merge_reasons(parts: list[str]) -> str:
    """`a: why; b: why` -> `a, b: why`: one reason said once."""
    order: list[str] = []
    labels: dict[str, list[str]] = {}
    for part in parts:
        label, sep, why = part.partition(": ")
        if not sep:
            label, why = "", part
        if why not in labels:
            order.append(why)
            labels[why] = []
        if label:
            labels[why].append(label)
    return "; ".join((", ".join(labels[w]) + ": " + w) if labels[w] else w
                     for w in order)


def _diff_text(a, b) -> str:
    da, db = _decimal(a), _decimal(b)
    if da is None or db is None:
        return ""
    diff = abs(da - db)
    if not any(isinstance(v, float) for v in (a, b)):
        return _total_text(int(diff) if diff == diff.to_integral_value()
                           else diff)
    return _total_text(float(diff)) if diff >= Decimal("0.000001") \
        else f"{float(diff):.3g}"


def _value_text(a, b):
    """Both totals as text, with enough digits to see that they differ."""
    ta, tb = _total_text(a), _total_text(b)
    if ta == tb and isinstance(a, float) and isinstance(b, float):
        return repr(a), repr(b)
    return ta, tb


def check_declared(runner, sql: str, plan: dict, *, target: str,
                   connection: str, contracts: dict, columns=None):
    """One `reconciles_with` entry, as a ResultFinding of RULE (severity
    warning). `plan`: {root, dataset, contract_path, uncommitted, keys,
    entry} (`uncommitted`: the contract differs from git's HEAD or changed
    in the agent session, so the citation asks to confirm it);
    `columns`: the file's result columns. Never raises: what can't be
    decided is `not_verified`, with the reason; a result without the key
    is `not_applicable` (the file may not build the dataset after all, as
    for the grain taken from its name)."""
    from truequery import resultcheck as RC
    from truequery.adapters import sql_gate
    entry = plan["entry"]
    relation, against = entry["relation"], str(entry["against"])
    keys = list(plan["keys"])
    measures = list(entry.get("measures") or [])
    tol = entry.get("tolerance") or None
    this, path = plan["dataset"], plan["contract_path"]
    cite = (f"declared in {path}{CITE_TAIL}"
            + (UNCOMMITTED_NOTE if plan.get("uncommitted") else ""))
    metrics: dict[str, Any] = {"relation": relation, "against": against,
                               "contract": path, "keys": keys,
                               "measures": measures, "tolerance": tol}
    k = ", ".join(keys)
    ms = ", ".join(measures)
    key_claim = {
        "equal": f"the contract says {this} and {against} are equal",
        "subset_of": (f"the contract says {this} is a subset of {against}: "
                      f"every key of {this} is in {against}"),
        "superset_of": (f"the contract says {this} is a superset of "
                        f"{against}: every key of {against} is in {this}"),
    }[relation]
    plural = "s" if len(measures) > 1 else ""
    # No apostrophes in why/fix: the hook shortens text between quotes as
    # SQL literals.
    fixes = {
        # Neutral on which is wrong: the query, or the declaration (a
        # relation in the wrong direction, a wrong against or keys).
        "default": (f"check which is wrong: if the query drops or adds rows "
                    f"it should not, change its filters and joins; if the "
                    f"query is right, ask the owner whether reconciles_with "
                    f"in {path} holds (its relation, against or keys may be "
                    f"wrong, or the data changed), and do not edit it "
                    "yourself"),
        "rounding": (f"a difference this small comes from floating-point "
                     f"arithmetic, not from missing or extra rows; if it is "
                     f"expected, ask the owner to declare a tolerance (for "
                     f"example tolerance: {{rel: 1.0e-9}}) in reconciles_with "
                     f"in {path}, and do not edit it yourself"),
    }

    def finding(status, why, display=(), fix=""):
        return RC.ResultFinding(
            rule=RULE, severity="warning", status=status, target=target,
            connection=connection, why=why, fix=fix, metrics=metrics,
            display=tuple(display))

    def undecided(reason):
        return finding("not_verified", f"{this} vs {against} not decided: "
                       f"{reason} ({cite})")

    if columns is not None:
        have = {str(c).lower() for c in columns}
        if not all(c.lower() in have for c in keys):
            return finding("not_applicable", (
                f"the result doesn't return the key of the {this} contract "
                f"this file is named after ({k}), so "
                f"reconciles_with ({against}) wasn't checked"))
    dialect = runner.dialect
    root = plan["root"]
    if against.lower().endswith(".sql") and os.path.realpath(
            os.path.join(root, against)) == os.path.realpath(
            os.path.join(root, target)):
        return undecided(f"{against} is this file itself, so the comparison "
                         "would always hold")
    left = Side(target, sql.strip().rstrip(";").strip(), True)
    try:
        right = read_side(against, root, dialect)
    except ValueError as exc:
        return undecided(str(exc))
    gate = sql_gate.check_readonly(right.sql, dialect)
    if not gate.ok:
        return undecided(f"{against} isn't a read-only query ({gate.reason})")
    pii_keys = RC.hidden_keys((left, right), dialect, keys, contracts) or any(
        (plan.get("columns") or {}).get(c, {}).get("pii") for c in keys)
    only = {"equal": ("left", "right"), "subset_of": ("left",),
            "superset_of": ("right",)}[relation]
    try:
        rec = run(runner, left, right, keys=keys, measures=measures,
                  expect="none", pii_keys=pii_keys, only=only, distinct=False,
                  left_columns=columns)
    except (ValueError, RuntimeError) as exc:
        text = str(exc).replace(f"the left side ({target})", f"{target}") \
            .replace(f"the right side ({against})", against) \
            .replace("the left side", target).replace("the right side", against)
        return undecided(text)
    m = rec.metrics
    m.pop("expect", None)
    metrics.update(m)
    lr, rr = m["left_rows"], m["right_rows"]
    open_parts = list(rec.not_checked)
    # (kind, text): kind is rows, keys, types, totals or rounding.
    broken: list[tuple[str, str]] = []
    display: list[str] = []

    # Keys on one side only, and whether a type mismatch explains them.
    sides = {"left": (left, right, this, against),
             "right": (right, left, against, this)}
    one_sided = {t: m[f"{t}_only"] for t in only if m.get(f"{t}_only")}
    typed: list[tuple[str, str, str]] = []
    if one_sided:
        firsts = []
        for side in (left, right):
            res, _ = runner.run(_first_key_sql(side, keys),
                                f"{RULE}: key types")
            firsts.append(res.rows[0] if res is not None and res.rows else None)
        if firsts[0] is not None and firsts[1] is not None:
            typed = [(c, _type_name(a), _type_name(b))
                     for c, a, b in zip(keys, firsts[0], firsts[1])
                     if _type_name(a) != _type_name(b)]
    type_bits: list[str] = []
    if relation == "equal" and lr != rr:
        broken.append(("rows", f"{this} has {_plural(lr, 'row')} and "
                               f"{against} {rr:,}"))
    for tag, n in one_sided.items():
        a, b, a_name, b_name = sides[tag]
        still = None
        if typed:
            res, _ = runner.run(_only_as_text_sql(a, b, keys),
                                f"{RULE}: keys compared as text")
            if res is not None and res.rows:
                still = int(res.rows[0][0] or 0)
        if still is not None and still < n:
            matched = ("all match" if still == 0 else
                       f"{n - still:,} of them match")
            type_bits.append(f"{_plural(n, 'key')} ({k}) of {a_name} "
                             f"{'is' if n == 1 else 'are'} not in {b_name} "
                             f"({matched} when compared as text)")
            continue
        broken.append(("keys", f"{_plural(n, 'key')} ({k}) of {a_name} "
                               f"{'is' if n == 1 else 'are'} not in {b_name}"))
        rows = rec.examples.get(tag)
        if rows:
            shown = "; ".join(", ".join(RC._cell(v) for v in r) for r in rows)
            more = (f"first {len(rows)} of {n:,}" if n > len(rows)
                    else _plural(n, "key"))
            display.append(f"keys of {a_name} not in {b_name} ({k}; {more}): "
                           f"{shown}")
        elif rec.examples_hidden and rec.examples_hidden not in display:
            display.append(rec.examples_hidden)

    if type_bits:
        col, ta, tb = typed[0]
        broken.append(("types", (
            f"the key types differ: {col} is {ta} in {this} and {tb} in "
            f"{against}, so keys that look the same do not match: "
            + "; ".join(type_bits))))
    # Totals: whole totals for equal; over the keys both have for a subset.
    scope = ""
    if measures:
        totals = rec.totals
        if relation != "equal":
            scope = " over the keys both have"
            pair: dict[str, list] | None = {c: [None, None] for c in measures}
            for at, (a, b) in enumerate(((left, right), (right, left))):
                res, why = runner.run(_shared_totals_sql(a, b, keys, measures),
                                      f"{RULE}: shared-key totals")
                if res is None or not res.rows:
                    open_parts.append(f"totals over the keys both have: {why}")
                    pair = None
                    break
                for i, c in enumerate(measures):
                    pair[c][at] = res.rows[0][1 + i]
            totals = pair
        if totals is not None:
            same = {c: declared_same(a, b, tol) for c, (a, b) in totals.items()}
            metrics["totals_equal"] = same
            for c in (c for c, ok in same.items() if not ok):
                a, b = totals[c]
                ta, tb = _value_text(a, b)
                diff = _diff_text(a, b)
                display.append(
                    f"total of {c}{scope}: {ta} in {this}, {tb} in {against}"
                    + (f" (difference {diff}" if diff else " (")
                    + f"{'; ' if diff else ''}{_tolerance_text(tol, bool(diff))})")
                rounding = (not tol and any(isinstance(v, float) for v in (a, b))
                            and same_total(a, b))
                if rounding:
                    broken.append(("rounding", (
                        f"the total of {c} differs{scope} only by "
                        "floating-point rounding (under one part in a "
                        "billion; compared exactly, no tolerance declared)")))
                else:
                    broken.append(("totals", (
                        f"the total of {c} differs{scope} ("
                        f"{_tolerance_text(tol, bool(diff))})")))
    # Which comparison and which side: several entries can each leave rows
    # out, and the Result line lists them together.
    sides = [f"{_plural(n, 'row')} of {name}" for n, name in (
        (m.get("left_null_keys", 0), this), (m.get("right_null_keys", 0),
                                              against)) if n]
    null_note = (f"; {' and '.join(sides)} with a NULL key ({k}) left out of "
                 f"the comparison of {this} with {against}" if sides else "")
    metrics["not_checked"] = open_parts
    if broken:
        kinds = {kind for kind, _ in broken}
        if relation == "equal":
            claim = key_claim
        elif kinds & {"keys", "types"}:
            claim = key_claim + (f", with the same total{plural} of {ms} over "
                                 "the keys both have"
                                 if kinds & {"totals", "rounding"} else "")
        else:
            claim = (f"the contract says the total{plural} of {ms} in {this} "
                     f"and {against} agree over the keys both have")
        if kinds == {"rounding"}:
            fix = fixes["rounding"]
        elif "types" in kinds:
            col, ta, tb = typed[0]
            # Which type is right is the owner's call, not ours: a cast
            # is one option, never the default fix.
            fix = (f"ask the owner which type {col} should have ({ta} in "
                   f"{this}, {tb} in {against}) and do not change it before "
                   f"they answer; if it is {tb}, one option is a cast in the "
                   f"query, for example CAST({col} AS "
                   f"{_CAST_TO.get(tb, 'TEXT')}) AS {col}"
                   + ("" if kinds == {"types"} else f"; then {fixes['default']}"))
        else:
            fix = fixes["default"]
        return finding("fail", f"{'; '.join(t for _, t in broken)}, but {claim} "
                       f"({cite}){null_note}", display, fix)
    if open_parts:
        return undecided(_merge_reasons(open_parts))
    short = {"equal": f"{this} and {against} are equal on rows and keys ({k}",
             "subset_of": f"{this} is a subset of {against} ({k}",
             "superset_of": f"{this} is a superset of {against} ({k}"}[relation]
    if measures:
        bits = [f"{x} {tol[x]}" for x in ("abs", "rel") if x in (tol or {})]
        short += (f"; the total{plural} of {ms} "
                  f"{'match' if len(measures) > 1 else 'matches'}"
                  + (f"{scope}, within the declared tolerance ("
                     f"{' or '.join(bits)}" + ")" if tol else f" exactly{scope}"))
    return finding("pass", f"{short}), as {cite}{null_note}")


CITE_TAIL = " reconciles_with by the owner"
# The waivers' words for a declaration nobody committed yet.
UNCOMMITTED_NOTE = "; " + _UNCOMMITTED


def cite_once(findings: list) -> list:
    """Several declared comparisons that pass name their contract once: the
    last one says `all as declared in …`, the others drop it (the Result
    line lists them together)."""
    from dataclasses import replace
    passing = [i for i, f in enumerate(findings)
               if f.rule == RULE and f.status == "pass"
               and ", as declared in " in f.why]
    if len(passing) < 2:
        return findings
    out = list(findings)
    for i in passing:
        f = out[i]
        head, _, tail = f.why.partition(", as declared in ")
        path, _, rest = tail.partition(CITE_TAIL)
        if i == passing[-1]:
            out[i] = replace(f, why=f"{head}, all as declared in {path}"
                                    f"{CITE_TAIL}{rest}")
        else:   # the note, like the citation, is said once (on the last)
            if rest.startswith(UNCOMMITTED_NOTE):
                rest = rest[len(UNCOMMITTED_NOTE):]
            out[i] = replace(f, why=head + rest)
    return out
