"""Who owns the truth behind a result finding, and what may waive it.

- **Our own guesses** (`result/join-fanout`, `result/empty-result`,
  `result/all-null-column`, `result/value-not-in-column`,
  `result/null-input-column`, a grain the agent gave with `--grain`, and
  `verify --reconcile`'s flag mode): `truequery ignore add` hides them as it
  always did, printed as an override with its reason.
- **Findings from a declaration** (`result/metric-reconciles`: a metric in
  `metrics/`; `result/duplicate-output-grain` when the grain is a
  contract's key, linked by the file's name, `built_by` or `--dataset`;
  `result/row-reconciliation` from a contract's `reconciles_with`, one
  declaration per entry):
  no ignore hides them. `truequery ignore add ... --declaration <id>`
  files a waiver request: the finding stays open, counts under Found and
  keeps the exit code, and the receipt says "waiver requested with
  truequery ignore add, not approved by the owner". Only the owner waives
  one, with an `exceptions:` entry (reason, expires) in the contract or
  metric file.

An ignore entry names one declaration, never every comparison in a file:
an entry without `declaration` never matches a declared finding, and an
entry with one is only ever a request, however it was written.

Declaration ids: `metric:<name>`, `contract:<dataset>:key`, and
`contract:<dataset>:reconciles_with:<against>` (one entry of a contract's
`reconciles_with`).

Imports nothing that reads a database: the hooks load it.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone

METRIC = "result/metric-reconciles"
GRAIN = "result/duplicate-output-grain"
RECONCILE = "result/row-reconciliation"
# The check inside a declaring file -> the rule its findings carry.
CHECK_RULES = {"metric": METRIC, "key": GRAIN, "reconciles_with": RECONCILE}
DECLARABLE = (METRIC, GRAIN, RECONCILE)
REQUEST_KIND = "waiver_request"


def metric_id(name: str) -> str:
    return f"metric:{name}"


def key_id(dataset: str) -> str:
    return f"contract:{dataset}:key"


def reconciles_id(dataset: str, against: str) -> str:
    """One entry of a contract's `reconciles_with`: `against` as the
    contract writes it (a table name, or a .sql path with `/`)."""
    return f"contract:{dataset}:reconciles_with:{against}"


@dataclass(frozen=True)
class Declaration:
    id: str
    kind: str          # "metric" | "contract"
    name: str          # the metric, or the contract's dataset
    check: str         # "metric" | "key" | "reconciles_with:<against>"
    rule: str


def parse_id(text: str) -> Declaration:
    """A declaration id, or ValueError saying what one looks like."""
    from truequery.contract_v2 import (is_reconcile_against,
                                       is_valid_dotted_ident, is_valid_ident)
    shape = ("a declaration id is metric:<name>, contract:<dataset>:key or "
             "contract:<dataset>:reconciles_with:<against>")
    raw = str(text or "").strip()
    kind, _, rest = raw.partition(":")
    if kind == "metric" and is_valid_ident(rest):
        return Declaration(raw, "metric", rest, "metric", METRIC)
    if kind == "contract" and rest:
        if rest.endswith(":key") and is_valid_dotted_ident(rest[:-4]):
            return Declaration(raw, "contract", rest[:-4], "key", GRAIN)
        dataset, sep, against = rest.partition(":reconciles_with:")
        if sep and is_valid_dotted_ident(dataset) and \
                is_reconcile_against(against):
            return Declaration(raw, "contract", dataset,
                               f"reconciles_with:{against}", RECONCILE)
    raise ValueError(f"not a declaration id: {raw!r} ({shape})")


def declaration_of(finding) -> str | None:
    value = (getattr(finding, "metrics", None) or {}).get("declaration")
    return value if isinstance(value, str) else None


def today() -> date:
    """Today's date in UTC (tests replace this)."""
    return datetime.now(timezone.utc).date()


# -- ignores.json entries -----------------------------------------------------------
def is_request(entry: dict) -> bool:
    """An entry that names a declaration (or says it is a request) is a
    waiver request: it never hides anything."""
    return bool(entry.get("declaration")) or entry.get("kind") == REQUEST_KIND


def file_entries(root: str, rel: str | None, sql: str, dialect) -> list[dict]:
    """The `result/...` entries of .truequery/ignores.json for this file
    whose statement hash still matches its text."""
    if rel is None:
        return []
    from truequery import engine as E
    entries = [i for i in E.load_ignores(root)
               if str(i.get("rule", "")).startswith("result/")
               and i.get("path") == rel]
    if not entries:
        return []
    hashes = {h for _, _, h in E.statement_spans(rel, sql, dialect)}
    return [i for i in entries if i.get("stmt") in hashes]


# -- exceptions in the declaring file -------------------------------------------------
def _exceptions(decl: Declaration, contracts: dict, metrics: dict) -> list:
    if decl.kind == "metric":
        spec = metrics.get(decl.name.lower()) or {}
        return list(spec.get("exceptions") or [])
    from truequery.resultcheck import dataset_contract
    contract = dataset_contract(contracts, decl.name) or {}
    return [e for e in contract.get("exceptions") or []
            if isinstance(e, dict) and same_check(e.get("check"), decl.check)]


def same_check(a, b) -> bool:
    """An exception's `check` and a declaration's: `reconciles_with:<x>`
    compares x as reconciles_with does (a table name case-insensitively, a
    .sql path with `/`), so an exception names exactly one entry."""
    a, b = str(a or ""), str(b or "")
    prefix = "reconciles_with:"
    if a.startswith(prefix) and b.startswith(prefix):
        from truequery.contract_v2 import reconcile_against_key
        return (reconcile_against_key(a[len(prefix):])
                == reconcile_against_key(b[len(prefix):]))
    return a == b


def _covers(exc: dict, rel: str | None) -> bool:
    files = exc.get("files")
    if files is None:
        return True
    return rel is not None and rel in files


FAR_DAYS = 365


def far_ahead(expires: str, today_: date | None = None) -> bool:
    """An exception ending more than a year from today (a warning, not an
    error: an exception should end soon)."""
    from datetime import timedelta
    try:
        end = date.fromisoformat(str(expires))
    except ValueError:
        return False
    return end > (today_ or today()) + timedelta(days=FAR_DAYS)


def exception_warnings(root: str, today_: date | None = None) -> list[dict]:
    """{file, kind, message} for each exception that ends more than a year
    ahead, for `truequery contract validate`."""
    from truequery import project as P
    c_src: dict = {}
    m_src: dict = {}
    try:
        contracts, _ = P.load_contracts_reporting(root, sources=c_src)
        metrics, _ = P.load_metrics_reporting(root, contracts, sources=m_src)
    except Exception:  # noqa: BLE001 - validate reports the errors itself
        return []
    out = []
    for kind, items, src in (("contract", contracts, c_src),
                             ("metric", metrics, m_src)):
        for key, spec in sorted(items.items()):
            for i, exc in enumerate(spec.get("exceptions") or []):
                if far_ahead(exc.get("expires"), today_):
                    out.append({"file": src.get(key, key), "kind": kind,
                                "message": f"exceptions[{i}] expires on "
                                           f"{exc['expires']}, more than a year "
                                           "ahead: an exception should end "
                                           "soon"})
    return out


# -- declarations that can't be used ---------------------------------------------------
def invalid_declarations(root: str) -> list[str]:
    """One sentence per contract or metric file that doesn't load, said
    where its checks would have run: a broken or duplicate declaration
    must not drop its check without a word."""
    from truequery import project as P
    try:
        contracts, c_problems = P.load_contracts_reporting(root)
        _, m_problems = P.load_metrics_reporting(root, contracts)
    except Exception:  # noqa: BLE001 - a broken DATA.md is said elsewhere
        return []
    out = []
    for problems, tail in ((c_problems, "its key, reconciles_with and "
                                         "exceptions weren't used"),
                           (m_problems, "its checks didn't run")):
        for problem in problems:
            path, sep, why = problem.partition(": ")
            if not sep or not path.lower().endswith((".yaml", ".yml")):
                path, why = "a contract or metric", problem
            out.append(f"{path} is not valid ({why.strip()}): {tail}")
    return out


# -- the decision for one run ---------------------------------------------------------
@dataclass
class Outcome:
    checks: list
    open_slugs: list[str] = field(default_factory=list)
    hidden: dict = field(default_factory=dict)       # rule -> [why it's hidden]
    requested: list = field(default_factory=list)    # {rule, declaration, reason}
    excepted: list = field(default_factory=list)     # {rule, declaration, source, reason, expires, uncommitted}
    not_waivable: list = field(default_factory=list)  # {rule, declaration, source}
    hidden_ids: set = field(default_factory=set)     # id() of each hidden finding

    def is_open(self, finding) -> bool:
        """A failing finding no ignore hid (two grain checks can share a
        rule: one declared, one from --grain)."""
        return finding.status == "fail" and id(finding) not in self.hidden_ids

    @property
    def hidden_slugs(self) -> list[str]:
        return sorted(self.hidden)

    def override_lines(self) -> list[tuple[str, str]]:
        """(rule, why) for the receipt's Ignored lines."""
        return [(rule, "; ".join(self.hidden[rule])) for rule in
                self.hidden_slugs]

    def session_fields(self) -> dict:
        """What session.json keeps for the review receipt (only when set)."""
        out: dict = {}
        if self.requested:
            out["requested"] = [{"rule": r["rule"],
                                 "declaration": r["declaration"]}
                                for r in self.requested]
        if self.excepted:
            out["excepted"] = [{k: e[k] for k in ("rule", "declaration",
                                                  "source", "expires",
                                                  "uncommitted")}
                               for e in self.excepted]
        return out

    def evidence_fields(self) -> dict:
        """For the evidence record: ids, files and dates, never a reason
        or a value (only when set)."""
        out: dict = {}
        if self.requested:
            out["waiver_requests"] = [{"rule": r["rule"],
                                       "declaration": r["declaration"]}
                                      for r in self.requested]
        if self.excepted:
            out["excepted"] = [{k: e[k] for k in ("rule", "declaration",
                                                  "source", "expires")}
                               for e in self.excepted]
        return out


IGNORE_WORDS = "ignored: {reason}, added with truequery ignore add"
ALLOW_WORDS = "ignored: --allow-result was passed"


def resolve(checks: list, *, root: str, rel: str | None, sql: str, dialect,
            contracts: dict | None = None, allow_result=(),
            today_: date | None = None, changed=None) -> Outcome:
    """Apply ignores, waiver requests and the owner's exceptions to one
    run's findings. Declared findings: an exception that covers the file
    and hasn't expired makes the finding `excepted` (not a fail); an
    expired one leaves it open and says so; a request is recorded and
    changes nothing else. Own guesses: an ignore entry without a
    declaration, or `--allow-result`, hides them as an override.
    `changed`: the set of declaring files that differ from git's HEAD or
    changed during the agent session (read lazily when None); an
    exception in one of them is marked uncommitted."""
    entries = file_entries(root, rel, sql, dialect)
    allow = set(allow_result or ())
    out = Outcome(checks=[])
    metrics_cache: dict = {}
    sources: dict = {}

    def metrics() -> dict:
        if "m" not in metrics_cache:
            from truequery import project as P
            try:
                metrics_cache["m"] = P.load_metrics_reporting(
                    root, contracts)[0]
            except Exception:  # noqa: BLE001 - a broken metrics/ isn't this
                metrics_cache["m"] = {}
        return metrics_cache["m"]

    def source(decl: Declaration) -> str:
        if decl.id not in sources:
            from truequery import project as P
            found = None
            try:
                found = P.declaration_source(root, decl.kind, decl.name)
            except Exception:  # noqa: BLE001 - wording only
                pass
            sources[decl.id] = found or ("metrics/" if decl.kind == "metric"
                                         else "contracts/")
        return sources[decl.id]

    changed_cache: dict = {}

    def uncommitted(path: str) -> bool:
        if "c" not in changed_cache:
            if changed is not None:
                changed_cache["c"] = set(changed)
            else:
                try:
                    from truequery import hook
                    changed_cache["c"] = hook.declared_change_paths(root)
                except Exception:  # noqa: BLE001 - unknown: not marked
                    changed_cache["c"] = set()
        return path in changed_cache["c"]

    when = (today_ or today()).isoformat()
    for c in checks:
        decl_text = declaration_of(c)
        if c.status != "fail":
            out.checks.append(c)
            continue
        if decl_text:
            try:
                decl = parse_id(decl_text)
            except ValueError:
                decl = None
            if decl is not None:
                excs = [e for e in _exceptions(decl, contracts or {},
                                               metrics())
                        if _covers(e, rel)]
                live = [e for e in excs if str(e.get("expires")) >= when]
                if live:
                    exc = max(live, key=lambda e: str(e["expires"]))
                    src = source(decl)
                    fresh = uncommitted(src)
                    out.excepted.append({
                        "rule": c.rule, "declaration": decl.id, "source": src,
                        "reason": exc["reason"], "expires": exc["expires"],
                        "uncommitted": fresh,
                        "far": far_ahead(exc["expires"], today_)})
                    c = replace(c, status="excepted", metrics={
                        **c.metrics, "exception": {"source": src,
                                                   "expires": exc["expires"],
                                                   "uncommitted": fresh}})
                    out.checks.append(c)
                    continue
                if excs:
                    exc = max(excs, key=lambda e: str(e["expires"]))
                    src = source(decl)
                    c = replace(c, why=(
                        f"{c.why}; the exception in {src} expired on "
                        f"{exc['expires']}"), metrics={
                        **c.metrics, "exception_expired": {
                            "source": src, "expires": exc["expires"]}})
            reasons = []
            for e in entries:
                if (is_request(e) and e["rule"] == c.rule
                        and e.get("declaration") == decl_text
                        and e.get("reason") not in reasons):
                    reasons.append(e.get("reason") or "")
            for reason in reasons:
                out.requested.append({"rule": c.rule, "declaration": decl_text,
                                      "reason": reason})
            if c.rule in allow:
                out.not_waivable.append({
                    "rule": c.rule, "declaration": decl_text,
                    "source": source(decl) if decl else "its declaring file"})
            out.checks.append(c)
            continue
        why = []
        for e in entries:
            if not is_request(e) and e["rule"] == c.rule:
                text = IGNORE_WORDS.format(
                    reason=(e.get("reason") or "no reason given").strip())
                if text not in why:
                    why.append(text)
        if c.rule in allow and ALLOW_WORDS not in why:
            why.append(ALLOW_WORDS)
        if why:
            out.hidden.setdefault(c.rule, [])
            out.hidden[c.rule] += [w for w in why if w not in out.hidden[c.rule]]
            out.hidden_ids.add(id(c))
        out.checks.append(c)
    out.open_slugs = sorted({c.rule for c in out.checks if out.is_open(c)})
    return out


def finding_tag(finding, outcome: Outcome) -> str:
    """What follows a failing finding's line on stdout or in a hook
    message: the declaration, and whether it's hidden or requested."""
    decl = declaration_of(finding)
    if decl:
        # The id once: a why that names it already (the file's link, a
        # linked metric) doesn't get it again.
        bits = [] if decl in finding.why else [decl]
        if any(r["declaration"] == decl and r["rule"] == finding.rule
               for r in outcome.requested):
            bits.append("waiver requested with truequery ignore add, not approved by the owner")
        return f" ({'; '.join(bits)})" if bits else ""
    if id(finding) in outcome.hidden_ids:
        return f" ({'; '.join(outcome.hidden[finding.rule])})"
    return ""
