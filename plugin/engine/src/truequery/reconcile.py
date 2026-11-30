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
            with open(real, encoding="utf-8") as handle:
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
    return f"({side.sql}) AS {alias}"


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
        pii_keys: bool) -> Reconciliation:
    """The comparison. `runner` is resultcheck.Runner (gate, caps). Raises
    RuntimeError(reason) when not even the row counts could be read."""
    rec = Reconciliation(left, right, expect, list(keys), list(measures))
    rec.severity = "info" if expect == "none" else "error"
    m = rec.metrics
    m.update({"expect": expect, "keys": list(keys), "measures": list(measures)})
    # 1. Each side's columns (no rows), so a missing name gets a plain answer.
    for tag, side in (("left", left), ("right", right)):
        res, why = runner.run(f"SELECT * FROM {_wrap(side, '_tq_s')} LIMIT 0",
                              f"{RULE}: {tag} columns")
        if res is None:
            raise RuntimeError(f"the {tag} side couldn't run: {why}")
        have = {str(c).lower() for c in res.columns}
        missing = [c for c in [*keys, *measures] if c.lower() not in have]
        if missing:
            raise ValueError(f"the {tag} side ({side.label}) has no column "
                             f"{', '.join(missing)} (it has "
                             f"{', '.join(str(c) for c in res.columns)})")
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
        for tag, side in (("left", left), ("right", right)):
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
                rec.examples_hidden = ("examples not shown: a key column is "
                                       "personal data (pii) in a contract")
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
    return out
