"""Reporters shared by the CLI and the hook: text, JSON, SARIF, and the
review receipt. All deterministic: sorted input, sorted output,
``sort_keys`` JSON."""

from __future__ import annotations

import json

from truequery import engine as E
from truequery import project as P
from truequery import shellarg as SA
from truequery import std_registry
from truequery import projectread as PR
from truequery.schema import STANDARD_VERSION
from truequery.words import plural

SEVERITY_RANK = {"error": 3, "warning": 2, "advisory": 1, "info": 0}

MAX_LISTED = 10  # receipt lines name at most this many files

SARIF_LEVEL = {"error": "error", "warning": "warning",
               "advisory": "note", "info": "none"}

# Static recall limits: things no file-level check can see. The receipt
# names each one that applies to the files in front of it, so a pass
# means something and the line isn't boilerplate.
DIVISION_LIMIT = ("integer division between columns: column types aren't "
                  "known from files alone")
PROJECT_LIMIT = ("dbt, incremental-model and Airflow rules beyond the 4 "
                 "project checks")
# The data line when this run didn't read the data. TrueQuery reads local
# data files, database files and Postgres tables a contract points to
# (`review --data`, `truequery verify`); BigQuery and Snowflake not yet.
DATA_LIMIT = ("your data: no contract points at a local data file or a "
              "database table, so none was read (BigQuery and Snowflake: "
              "not yet)")
# The same, when result checks read the declared database this session:
# only the contracts weren't checked against it.
DATA_LIMIT_RESULTS = ("contracts against your data: no contract points at a "
                      "local data file or a database table (BigQuery and "
                      "Snowflake: not yet)")
DATA_NOT_READ = ("your data: not read in this run. Run `truequery review "
                 "--data` to check {names} against the contracts")
PANDAS_LIMIT = ("pandas: only DataFrames a file builds or annotates "
                "itself are followed; what a column means (money, units, "
                "time zones) needs contracts")

# How the receipt names a finding's git attribution.
ATTRIBUTION_WORDS = {"new": "new", "existing": "already committed",
                     "attribution unknown": "can't tell if new: no git history"}


def _divides(results) -> bool:
    """True when a checked SQL file divides (a `/` token outside comments
    and strings). Only files the checker read are looked at: a file it
    skipped (over the size limit, unparseable) is listed as not checked
    already, and must not be read here either. A file that can't be
    tokenized counts as dividing."""
    from sqlglot.tokens import Tokenizer, TokenType
    for result in results:
        texts = [f.sql for f in result.fragments if f.checked]
        if result.kind == "sql" and result.verified:
            try:
                with PR.open_text(result.path) as handle:
                    texts.append(handle.read())
            except Exception:
                return True
        for text in texts:
            try:
                tokens = Tokenizer().tokenize(text)
            except Exception:
                return True
            if any(t.token_type == TokenType.SLASH for t in tokens):
                return True
    return False


def recall_limits(results) -> list[str]:
    limits = []
    if _divides(results):
        limits.append(DIVISION_LIMIT)
    if any(r.kind == "project" for r in results):
        limits.append(PROJECT_LIMIT)
    if any(r.pandas for r in results):
        limits.append(PANDAS_LIMIT)
    return limits


def finding_to_dict(finding, tool_version: str) -> dict:
    return {
        "rule": finding.rule,
        "severity": finding.severity,
        "mode": finding.mode,
        "evidence_level": finding.evidence,
        "location": {"file": finding.file, "line": finding.line,
                     "col": finding.col},
        "snippet": finding.snippet,
        "why": finding.why,
        "fix": finding.fix,
        "standard_ref": f"{finding.rule} (standard-{STANDARD_VERSION})",
        "tool_version": tool_version,
    }


def all_findings(results) -> list:
    out = [f for r in results for f in r.findings]
    out.sort(key=lambda f: (f.file, f.line, f.col, f.rule))
    return out


def all_diagnostics(results) -> list:
    out = [d for r in results for d in r.diagnostics]
    out.sort(key=lambda d: (d.file, d.message))
    return out


def render_text(results, tool_version: str) -> str:
    lines = []
    for finding in all_findings(results):
        # Each on one line, whatever the file's name or its SQL holds.
        lines.append(SA.shown(
            f"{finding.file}:{finding.line}:{finding.col} "
            f"[{finding.severity}] {finding.rule} — {finding.why}"))
        lines.append(SA.shown(f"    fix: {finding.fix}"))
    return "\n".join(lines)


def python_sql_summary(results) -> dict:
    """Per .py file: fragment counts, and where the unchecked SQL is."""
    out = {}
    for result in results:
        if not result.fragments:
            continue
        entry = E.fragment_counts(result)
        for status in ("static", "templated"):  # how the checked SQL was built
            entry[status] = sum(1 for f in result.fragments
                                if f.status == status)
        entry["not_checked"] = [
            {"line": f.line, "col": f.col, "reason": f.reason}
            for f in result.fragments if not f.checked]
        out[result.rel] = entry
    return out


def render_json(results, tool_version: str, modes: list[str],
                receipt: dict | None = None) -> str:
    doc = {
        "schema_version": 1,
        "standard": STANDARD_VERSION,
        "tool": "truequery",
        "tool_version": tool_version,
        "offline": True,
        "modes": sorted(set(modes)),
        "files": [r.rel for r in results],
        "findings": [finding_to_dict(f, tool_version)
                     for f in all_findings(results)],
        "diagnostics": [{"file": d.file, "message": d.message,
                           "detail": d.detail}
                        for d in all_diagnostics(results)],
        "python_sql": python_sql_summary(results),
        # .py files the pandas checks read (added in 0.1.5).
        "pandas_files": sorted(r.rel for r in results if r.pandas),
    }
    if receipt is not None:
        doc["receipt"] = receipt
    return json.dumps(doc, indent=2, sort_keys=True)


def render_sarif(results, tool_version: str) -> str:
    implemented = {slug: rec for slug, rec in std_registry.RECORDS.items()
                   if rec["implemented"]}
    rules = [{
        "id": slug,
        "name": rec["title"],
        "shortDescription": {"text": rec["title"]},
        "properties": {"tier": rec["tier"], "enabled": rec["enabled"]},
    } for slug, rec in sorted(implemented.items())]
    rules.append({
        "id": "parse-error",
        "name": "Unparsable statement (diagnostic, not a rule)",
        "shortDescription": {
            "text": "A statement could not be parsed, so it was not checked."},
    })
    rules.sort(key=lambda r: r["id"])
    sarif_results = []
    for finding in all_findings(results):
        sarif_results.append({
            "ruleId": finding.rule,
            "level": SARIF_LEVEL.get(finding.severity, "warning"),
            "message": {"text": f"{finding.why} Fix: {finding.fix}"},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": finding.file},
                    "region": {"startLine": finding.line,
                               "startColumn": finding.col},
                }}],
            "properties": {"mode": finding.mode,
                           "evidence_level": finding.evidence},
        })
    for diagnostic in all_diagnostics(results):
        text = diagnostic.message
        if diagnostic.detail:
            text += f" Detail: {diagnostic.detail}"
        sarif_results.append({
            "ruleId": "parse-error",
            "level": "warning",
            "message": {"text": text},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": diagnostic.file},
                }}],
        })
    doc = {
        "version": "2.1.0",
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "runs": [{
            "tool": {"driver": {
                "name": "truequery",
                "version": tool_version,
                "informationUri": "https://github.com/Analytically-ai/truequery",
                "rules": rules,
            }},
            "results": sarif_results,
        }],
    }
    return json.dumps(doc, indent=2, sort_keys=True)


def judgment_in_scope(modes=None) -> list[dict]:
    """Judgment-only sql records the review teaches but no check runs,
    limited to the review's modes (an explore practice is out of scope
    in a build review)."""
    modes = set(modes or [])
    out = []
    for slug, rec in sorted(std_registry.RECORDS.items()):
        if rec["domain"] != "sql" or rec["enforcement"] != "judgment":
            continue
        if modes and not (set(rec["modes"]) & modes):
            continue
        out.append({"rule": slug, "title": rec["title"]})
    return out


_plural = plural


def build_receipt(results, modes: list[str], contracts: dict,
                  tables_referenced: list[str],
                  tier_overrides: dict | None = None,
                  rule_settings: str | None = None,
                  invalid_contracts: list[str] | None = None,
                  invalid_metrics: list[str] | None = None,
                  contracts_changed: list[str] | None = None,
                  data: dict | None = None,
                  local_data: list[str] | None = None,
                  result_checks: dict | None = None,
                  declared_changed: dict | None = None,
                  user_config_changed: dict | None = None,
                  session_record: str | None = None) -> dict:
    """`data` is this run's `review --data` result (None: data not read);
    `local_data` names the contracts whose data could be read here;
    `result_checks` is hook.result_check_summary (None: no database)."""
    findings = all_findings(results)
    counts = {"error": 0, "warning": 0, "advisory": 0, "info": 0}
    attributed: dict[str, dict[str, int]] = {}
    for finding in findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
        tag = getattr(finding, "_attribution", "")
        if tag in ("new", "existing", "attribution unknown"):
            slot = attributed.setdefault(tag, {})
            slot[finding.severity] = slot.get(finding.severity, 0) + 1
    # "Checked" counts only files the checker actually read: a file that
    # didn't parse, didn't decode or was over the size limit is listed
    # under "Not checked", never counted here too.
    sql = [r for r in results if r.kind == "sql" and r.verified]
    project = [r for r in results if r.kind == "project"]
    python = [r for r in results if E.fragment_counts(r)["checked"]]
    queries = sum(E.fragment_counts(r)["checked"] for r in python)
    pandas = [r for r in results if r.pandas]
    oversize = sorted({r.rel for r in results
                       if any(d.message == E.TOO_LARGE
                              for d in r.diagnostics)})
    odd = sorted({r.rel for r in results
                  if any(d.message == E.NOT_A_FILE for d in r.diagnostics)})
    unverified = sorted({r.rel for r in results if not r.verified}
                        - set(oversize) - set(odd))
    unparsed = sorted({r.rel for r in results
                       if any(E.parse_failed(d) for d in r.diagnostics)})
    procedural = sorted({r.rel for r in results
                         if any(E.is_procedural(d) for d in r.diagnostics)})
    missing = [t for t in tables_referenced
               if P.match_contract(t, contracts) is None]
    present = [t for t in tables_referenced
               if P.match_contract(t, contracts) is not None]
    drafts = [t for t in present
              if P.is_draft_contract(contracts[P.match_contract(t, contracts)])]
    consumers = sorted({k for r in results for k in r.key_lookups})
    narrow = sum(1 for r in results for s in r.suppressed if not s["broad"])
    broad = sum(1 for r in results for s in r.suppressed if s["broad"])
    contract_ev = f"{len(present)}/{len(tables_referenced)} tables"
    if drafts:
        contract_ev += f" ({len(drafts)} draft)"
    data_lines = None
    if data is not None:
        from truequery import dataverify  # only when the data was read
        data_lines = dataverify.receipt_lines(data)
        data_ev = dataverify.summary(data)
        data = dataverify.public_doc(data)
    elif local_data:
        data_ev = "not read in this run"
    else:
        data_ev = "no contract points at local data"
    return {
        "modes": sorted(set(modes)),
        "standard": STANDARD_VERSION,
        "files_checked": sum(1 for r in results
                             if r.kind not in ("macro", "embedded")
                             and r.verified),
        "sql_files": len(sql),
        "project_files": len(project),
        "python_files": len(python),
        "python_queries": queries,
        "pandas_files": len(pandas),
        "evidence": {
            "file": f"{plural(len(sql), 'SQL file')}",
            "python": (f"SQL in {plural(len(python), 'Python file')}, "
                       f"{plural(queries, 'query')}"
                       if python else "no SQL in Python files checked"),
            "project": (f"{plural(len(project), 'project file')}, preview checks"
                        if project else "no project files in scope"),
            "pandas": (f"pandas in {plural(len(pandas), 'Python file')}"
                       if pandas else "no pandas code checked"),
            "contract": contract_ev,
            "contract_consumers": consumers,
            "metadata": "no adapter",
            "data": data_ev,
        },
        "not_checked": {
            "unverified_files": unverified,
            # The same files by reason (a file can have both).
            "unparsed_files": unparsed,
            "procedural_files": procedural,
            "oversize_files": oversize,
            "not_regular_files": odd,
            "macro_files": sorted(r.rel for r in results if r.kind == "macro"),
            "embedded_sql_files": sorted(
                r.rel for r in results if E.is_embedded(r)),
            "embedded_sql_reasons": {
                r.rel: E.unchecked_reasons(r) or ["not checked"]
                for r in results if E.is_embedded(r)},
            "declared_clears": declared_clear_items(results, result_checks),
            "invalid_contracts": list(invalid_contracts or []),
            "invalid_metrics": list(invalid_metrics or []),
            "metadata": "no adapter",
            "data": data_ev,
            "recall_limits": recall_limits(results),
        },
        "data": data,
        "data_lines": data_lines,
        "local_data": list(local_data or []),
        "findings": counts,
        "contracts_referenced": tables_referenced,
        "contracts_missing": missing,
        "contracts_draft": drafts,
        "contracts_changed": list(contracts_changed or []),
        "judgment_in_scope": judgment_in_scope(modes),
        "ignores": {"narrow": narrow, "broad": broad},
        "attribution": attributed,
        "tier_overrides": tier_overrides or {},
        "rule_settings": rule_settings,
        "result_checks": result_checks,
        # Only when a hook session recorded a baseline and something under
        # contracts/, metrics/ or .truequery/ignores.json changed since.
        **({"declared_changed": {k: [list(c) for c in v]
                                 for k, v in declared_changed.items()}}
           if declared_changed and any(declared_changed.values()) else {}),
        # Only when a hook session recorded the user config's fingerprint
        # and it changed since: setting names, never values.
        **({"user_config_changed": user_config_json(user_config_changed)}
           if user_config_changed else {}),
        # "missing" or "older" (hook.session_record_missing).
        **({"session_record": session_record} if session_record else {}),
    }


def _listed(names: list[str]) -> str:
    shown = ", ".join(SA.shown(name) for name in names[:MAX_LISTED])
    if len(names) > MAX_LISTED:
        shown += f" and {len(names) - MAX_LISTED} more (--json lists all)"
    return shown


def _listed_items(items: list[str]) -> str:
    shown = "; ".join(SA.shown(item) for item in items[:MAX_LISTED])
    if len(items) > MAX_LISTED:
        shown += f"; and {len(items) - MAX_LISTED} more (--json lists all)"
    return shown


def _result_item(check: dict) -> str:
    by = "by the hook" if check.get("by") == "hook" else "by verify --query"
    open_ = check.get("open_findings") or []
    hidden = check.get("overridden") or []
    if open_:
        state = (f"open: {', '.join(open_)}"
                 + (", retry cap reached" if check.get("cap_reached") else ""))
    elif hidden or check.get("excepted"):
        state = "no open findings"
    else:
        state = "no findings"
    if hidden:
        state += f"; overridden, not fixed: {', '.join(hidden)}"
    requested = [f"{r.get('rule')} ({r.get('declaration')})"
                 for r in check.get("requested") or [] if isinstance(r, dict)]
    if requested:
        state += ("; waiver requested with truequery ignore add, not approved by the owner: "
                  + ", ".join(requested))
    excepted = [f"{e.get('rule')} ({e.get('declaration')}; exception in "
                f"{e.get('source')}, expires {e.get('expires')}"
                + ("; in an uncommitted change: confirm with the owner that "
                   "they wrote it" if e.get("uncommitted") else "") + ")"
                for e in check.get("excepted") or [] if isinstance(e, dict)]
    if excepted:
        state += "; excepted: " + ", ".join(excepted)
    if check.get("capped"):
        state += "; a limit stopped some checks"
    if check.get("undecided"):
        state += "; a reconciles_with comparison wasn't decided"
    return SA.shown(f"{check['file']} ({by}, {state})")


DECLARED_CLEAR = "cleared by a declared key, not checked against the data."
_CLEAR_SOURCE = {"contract": "a contract", "dbt": "a dbt test"}


def declared_clear_items(results, result_checks: dict | None = None) -> list[str]:
    """Each static finding a declared key alone kept quiet, as
    "<rule> on <file>:<line> (key <table> (<cols>) from a contract)".
    Left out for a file whose current text a check on the data settled
    (`result_checks`' checked entries with `declared_settled`) with the same
    declared keys: that one was checked against the data. A key changed
    since (the file's text unchanged) brings the line back."""
    settled = {(item.get("file"), token)
               for item in (result_checks or {}).get("checked") or []
               for token in item.get("declared_settled") or []}
    return clear_items(c for r in results
                       for c in getattr(r, "declared_clears", None) or []
                       if (c["file"], settled_token(c["rule"], declared_signature(c)))
                       not in settled)


def clear_items(clears) -> list[str]:
    """The items of the offline line, one per static finding a declared
    key alone kept quiet (engine's `declared_clears`), said once each."""
    out = []
    for c in clears:
        keys = "; ".join(
            f"{k['table']} ({', '.join(k['key'])}) from "
            f"{_CLEAR_SOURCE.get(k['source'], 'a dbt test')}"
            for k in c["keys"])
        item = f"{c['rule']} on {c['file']}:{c['line']} (key {keys})"
        if item not in out:
            out.append(item)
    return out


def declared_signature(clear: dict) -> list:
    """The declared keys a static finding was cleared by, as
    [[table, [columns], source]], sorted."""
    return sorted([k.get("table") or "", sorted(k.get("key") or []), k.get("source") or ""]
                  for k in clear.get("keys") or [])


def settled_token(rule: str, signature) -> str:
    """One `declared_settled` entry: the rule and the declared keys its
    check on the data settled it with. An entry written before keys were
    recorded (the rule alone) matches nothing, so the line comes back."""
    return f"{rule} {json.dumps(signature or [], separators=(',', ':'))}"


# Until W3-4b checks it on the data (owner, 2026-12-29), a `COUNT(*)` over
# an outer join that only a declared key keeps quiet is also a warning in
# `verify --query` and at the hook's end of turn. Its advice holds for both
# shapes the key can stand for: a lookup (COUNT(*) is right if the key holds)
# and a 1:1 extension (counting the joined table's rows is meant).
def clear_advice(keys) -> str:
    """`Before relying on this count, check that regions (rcode) has no
    repeated values in the data, or ask the user; if you meant to count
    regions rows, count its key column rcode instead of COUNT(*).`, naming
    every table and all its key columns from a clear's `keys`."""
    pairs, tables = [], []
    for k in keys or []:
        pair = (k.get("table") or "", tuple(k.get("key") or ()))
        if pair not in pairs:
            pairs.append(pair)
        if pair[0] not in tables:
            tables.append(pair[0])

    def holds(table, cols):
        what = ("no repeated values" if len(cols) == 1
                else "no repeated combinations of those values")
        return f"{table} ({', '.join(cols)}) has {what}"
    checks = " and ".join(holds(t, c) for t, c in pairs)
    if len(tables) == 1:
        cols = [c for t, cs in pairs for c in cs]
        cols = list(dict.fromkeys(cols))
        count = (f"count its key column {cols[0]}" if len(cols) == 1
                 else f"count one of its key columns ({', '.join(cols)})")
    else:
        count = "count one of that table's key columns"
    return (f"Before relying on this count, check that {checks} in the data, "
            f"or ask the user; if you meant to count {' or '.join(tables)} "
            f"rows, {count} instead of COUNT(*).")


def declared_clear_warnings(clears) -> list[str]:
    """One warning text per count-star finding a declared key alone kept
    quiet (no label: the caller adds `Warning` or `[TrueQuery] warning:`),
    each with the advice for its own keys; said once each."""
    out = []
    for c in clears:
        [item] = clear_items([c])
        text = f"{item}: {DECLARED_CLEAR} {clear_advice(c.get('keys'))}"
        if text not in out:
            out.append(text)
    return out


def declared_clear_line(items) -> str | None:
    """The one offline line for results cleared only by a declared key."""
    if not items:
        return None
    return f"{'Not checked':<13}{'; '.join(items)}: {DECLARED_CLEAR}"


def render_receipt(receipt: dict) -> str:
    """The receipt, in plain words: what was checked, what it found, and
    what was NOT checked and why. Column one is a fixed-width label."""
    ev = receipt["evidence"]
    nc = receipt["not_checked"]
    lines = ["TrueQuery receipt"]
    if receipt.get("rule_settings"):
        lines.append(f"{'Settings':<13}{receipt['rule_settings']}")
    elif receipt.get("tier_overrides"):
        lines.append(f"{'Settings':<13}tier overrides active (testing only)")
    checked = [_plural(receipt["sql_files"], "SQL file")]
    if receipt.get("python_files"):
        queries = receipt["python_queries"]
        checked.append(f"SQL in {_plural(receipt['python_files'], 'Python file')}"
                       f" ({queries} quer{'y' if queries == 1 else 'ies'})")
    if receipt.get("pandas_files"):
        checked.append(f"pandas in "
                       f"{_plural(receipt['pandas_files'], 'Python file')}")
    if receipt["project_files"]:
        checked.append(_plural(receipt["project_files"], "project file"))
    total = len(receipt["contracts_referenced"])
    if total:
        have = total - len(receipt["contracts_missing"])
        drafts = len(receipt.get("contracts_draft", []))
        contract = f"contracts for {have} of {_plural(total, 'table')}"
        if drafts:
            contract += f" ({drafts} draft)"
        if ev["contract_consumers"] and have:
            contract += f" (keys used by {', '.join(ev['contract_consumers'])})"
        checked.append(contract)
    lines.append(f"{'Checked':<13}" + " · ".join(checked))
    data_lines = receipt.get("data_lines")
    for i, text in enumerate((data_lines or {}).get("verified", [])):
        lines.append(f"{'Verified':<13}against the data: {text}" if i == 0
                     else f"{'':<13}{text}")
    result = receipt.get("result_checks") or {}
    if result.get("checked"):
        lines.append(f"{'Result':<13}checked against the data: "
                     + _listed_items([_result_item(c)
                                      for c in result["checked"]]))
    if result.get("inline_by_hook"):
        n = result["inline_by_hook"]
        lines.append(f"{'Result':<13}the hook also checked "
                     f"{_plural(n, 'query')} run inline with "
                     "sqlite3 or duckdb")
    counts = receipt["findings"]
    attributed = receipt.get("attribution", {})
    parts = []
    for severity in ("error", "warning", "advisory"):
        if not counts.get(severity):
            continue
        bits = [f"{attributed[tag][severity]} {ATTRIBUTION_WORDS[tag]}"
                for tag in ("new", "existing", "attribution unknown")
                if attributed.get(tag, {}).get(severity)]
        parts.append(_plural(counts[severity], severity)
                     + (f" ({'; '.join(bits)})" if bits else ""))
    open_results = sum(len(c.get("open_findings") or [])
                       for c in result.get("checked") or [])
    if open_results:
        if not parts:
            parts.append("no static findings")
        parts.append(_plural(open_results, "open result finding")
                     + " (see Result)")
    data_found = (data_lines or {}).get("found", [])
    if data_found:
        parts.append(_plural(len(data_found), "data failure"))
        lines.append(f"{'Found':<13}" + " · ".join(parts) + ":")
        lines.extend(f"{'':<13}{text}" for text in data_found)
    else:
        lines.append(
            f"{'Found':<13}"
            + (" · ".join(parts) or "no findings by the checks that ran")
        )
    for text in (data_lines or {}).get("warning", []):
        lines.append(f"{'Warning':<13}{text}")
    for text in (data_lines or {}).get("not_verified", []):
        lines.append(f"{'Not verified':<13}{text}")
    if result.get("not_checked"):
        todo = result["not_checked"]
        lines.append(f"{'Not checked':<13}results against the data: "
                     + _listed_items([f"{c['file']} ({c['reason']})"
                                      for c in todo])
                     + ("; run `truequery verify --query <file>` on each "
                        "read-only query before giving a number from it"
                        if any(c.get("action", True) for c in todo) else ""))
    clear = declared_clear_line(nc.get("declared_clears") or [])
    if clear:
        lines.append(clear)
    unverified = nc.get("unparsed_files", nc["unverified_files"])
    if unverified:
        lines.append(f"{'Not checked':<13}{_plural(len(unverified), 'file')} "
                     f"that didn't parse: {_listed(unverified)} (set "
                     "`dialect` in the DATA.md tq-config if they need one)")
    procedural = nc.get("procedural_files", [])
    if procedural:
        lines.append(f"{'Not checked':<13}{_plural(len(procedural), 'file')} "
                     f"with procedural code (PL/pgSQL, BEGIN … END), not "
                     f"looked inside yet: {_listed(procedural)}")
    oversized = nc.get("oversize_files", [])
    if oversized:
        lines.append(f"{'Not checked':<13}{_plural(len(oversized), 'file')} "
                     f"over the 10 MB limit: {_listed(oversized)}")
    odd = nc.get("not_regular_files", [])
    if odd:
        lines.append(f"{'Not checked':<13}{_plural(len(odd), 'file')} "
                     + ("that is not a regular file" if len(odd) == 1
                        else "that are not regular files")
                     + f" (a pipe, a device or a folder): {_listed(odd)}")
    macros = nc.get("macro_files", [])
    if macros:
        lines.append(f"{'Not checked':<13}{_plural(len(macros), 'dbt macro file')} "
                     f"(macro definitions are templates, not queries): "
                     f"{_listed(macros)}")
    embedded = nc.get("embedded_sql_files", [])
    reasons = nc.get("embedded_sql_reasons", {})
    for reason, words in (("built at run time", "SQL built at run time in"),
                          ("doesn't parse as SQL", "SQL that doesn't parse in")):
        files = [f for f in embedded if reason in reasons.get(f, [])]
        if files:
            lines.append(f"{'Not checked':<13}{words} "
                         f"{_plural(len(files), 'Python file')}: "
                         f"{_listed(files)}")
    other = [f for f in embedded if not set(reasons.get(f, [])) & {
        "built at run time", "doesn't parse as SQL"}]
    if other:
        lines.append(f"{'Not checked':<13}SQL inside "
                     f"{_plural(len(other), 'Python file')}: {_listed(other)}")
    for problem in nc.get("invalid_contracts", []):
        lines.append(f"{'Not checked':<13}invalid contract: {problem}")
    for problem in nc.get("invalid_metrics", []):
        lines.append(f"{'Not checked':<13}invalid metric: {problem}")
    if data_lines is not None:
        data_nc = data_lines.get("not_checked", [])
        data = receipt.get("data") or {}
        if not (data.get("datasets") or data_nc):
            data_nc = [DATA_LIMIT]
        for text in data_nc:
            lines.append(f"{'Not checked':<13}{text}")
        if data_lines.get("evidence"):
            lines.append(f"{'Evidence':<13}{data_lines['evidence']}")
    elif receipt.get("local_data"):
        names = receipt["local_data"]
        shown = ", ".join(names[:3]) + (f" and {len(names) - 3} more"
                                        if len(names) > 3 else "")
        lines.append(f"{'Not checked':<13}"
                     + DATA_NOT_READ.format(names=shown))
    else:
        ran = result.get("database_read")
        lines.append(f"{'Not checked':<13}"
                     f"{DATA_LIMIT_RESULTS if ran else DATA_LIMIT}")
    for limit in nc["recall_limits"]:
        lines.append(f"{'Not checked':<13}{limit}")
    ignores = receipt.get("ignores", {})
    if ignores.get("narrow") or ignores.get("broad"):
        lines.append(f"{'Ignored':<13}{ignores.get('narrow', 0)} line · "
                     f"{ignores.get('broad', 0)} file-wide "
                     "(file-wide ignores need a human)")
    if receipt["contracts_missing"]:
        lines.append(f"{'No contract':<13}"
                     + ", ".join(receipt["contracts_missing"]))
    if receipt.get("declared_changed"):
        lines.append(changed_line(receipt["declared_changed"]))
    uc_line = user_config_line(receipt.get("user_config_changed"))
    if uc_line:
        lines.append(uc_line)
    if receipt.get("session_record"):
        lines.append(record_line(receipt["session_record"]))
    if receipt.get("contracts_changed") and not (
            receipt.get("declared_changed") or {}).get("session"):
        changed = ", ".join(receipt["contracts_changed"])
        lines.append(f"{'Session':<13}Contracts changed in the last agent "
                     f"session: {changed} (confirm with the user)")
    scoped = receipt["judgment_in_scope"]
    if scoped:
        lines.append("Judgment calls (no check can decide these):")
        for entry in scoped:
            lines.append(f"  {entry['rule']}: {entry['title']}")
    return "\n".join(lines)


# -- result checks (`truequery verify --query`) ---------------------------------
# Line builders A1b and the join PR call too. Each takes ResultFinding-like
# objects (rule, status, target, why, metrics) and returns finished lines:
# a check that ran shows under Result (pass) or Found (fail); one that
# didn't shows under Not checked with its reason; an override shows as one.
def _subject(finding) -> str:
    table = (getattr(finding, "metrics", None) or {}).get("table")
    return table if finding.rule == "result/join-fanout" and table \
        else finding.target


def result_line(target: str, connection: str, dialect: str, findings,
                row_count: int | None) -> str | None:
    """`Result       <target> on <conn> (<dialect>): <passes> (<n> rows)`,
    or None when no check passed."""
    passed = [f.why for f in findings if f.status == "pass"]
    if not passed:
        return None
    rows = "" if row_count is None else f" ({_plural(row_count, 'row')})"
    return (f"{'Result':<13}{target} on {connection} ({dialect}): "
            + ", ".join(passed) + rows)


def result_found_line(findings) -> str | None:
    failed = [f for f in findings if f.status == "fail"]
    if not failed:
        return None
    by_sev: dict[str, int] = {}
    for f in failed:
        by_sev[f.severity] = by_sev.get(f.severity, 0) + 1
    counts = " · ".join(_plural(n, sev) for sev, n in sorted(by_sev.items()))
    detail = "; ".join(f"{f.rule} on {f.target}{_declared(f)}: {f.why}"
                       for f in failed)
    return f"{'Found':<13}{counts} ({detail})"


def _declared(finding) -> str:
    decl = (getattr(finding, "metrics", None) or {}).get("declaration")
    if not isinstance(decl, str) or decl in (getattr(finding, "why", "")
                                             or ""):
        return ""   # the why names it already
    return f" ({decl})"


def _unconfirmed(finding) -> bool:
    """A key that wasn't re-confirmed on the data (a measured one, or a
    declared one a verdict would clear a finding on): a warning of its
    own."""
    m = getattr(finding, "metrics", None) or {}
    return finding.status == "not_verified" and m.get("reconfirmed") is False \
        and m.get("key_source") in ("measured", "contract", "dbt")


def result_not_checked_lines(findings) -> list[str]:
    return [f"{'Not checked':<13}{f.rule} on {_subject(f)}: {f.why}"
            for f in findings if f.status in ("not_applicable", "not_verified")
            and not _unconfirmed(f)]


def result_not_verified_lines(findings) -> list[str]:
    """A key that doesn't hold now, or couldn't be checked again: not a
    finding, not a pass."""
    return [f"{'Not verified':<13}{f.rule} on {_subject(f)}: {f.why} (fix: {f.fix})"
            for f in findings if _unconfirmed(f)]


_SOURCE_WORDS = {"contract": "a confirmed contract",
                 "dbt": "a dbt test (not enforced by the database)"}


def keys_used_line(findings) -> str | None:
    """`Keys used` with each table whose key a check rested on and didn't
    come from the database itself: a contract, a dbt test, or measured
    facts (when, over how many rows, re-confirmed). None when every key
    was the database's own."""
    seen: list[str] = []
    entries = []
    for f in findings:
        m = getattr(f, "metrics", None) or {}
        entries.append((f, m))
        if m.get("group_key"):
            # The other key the GROUP BY holds settled a COUNT (S10).
            entries.append((f, {**(m.get("group_key_check") or {}),
                                "table": m.get("table"), "key": m["group_key"],
                                "key_source": m.get("group_key_source")}))
    for f, m in entries:
        source, table, key = m.get("key_source"), m.get("table"), m.get("key")
        if f.status not in ("pass", "fail") or not table or not key \
                or source not in ("contract", "dbt", "measured"):
            continue
        if m.get("declared_clear") and f.status == "fail" and "rows_now" not in m:
            continue   # the key settled nothing (the ON or the join's way)
        if source == "measured":
            words = (f"measured on {m.get('measured_at')} over "
                     f"{_plural(m.get('measured_rows') or 0, 'row')}, re-confirmed "
                     f"now over {_plural(m.get('rows_now') or 0, 'row')}")
        else:
            words = _SOURCE_WORDS[source]
            if m.get("reconfirmed") is True:
                words += (", re-confirmed on the data now over "
                          f"{_plural(m.get('rows_now') or 0, 'row')}")
            elif m.get("reconfirmed") is False and "rows_now" in m:
                # Checked, and it isn't a key on the data (review S8).
                words += ", doesn't hold on the data"
        text = f"{table} ({', '.join(key)}): {words}"
        if text not in seen:
            seen.append(text)
    return f"{'Keys used':<13}" + "; ".join(seen) if seen else None


def result_override_lines(overrides) -> list[str]:
    """(rule, target, why) triples a --allow-result flag or a narrow ignore
    hid; `why` is e.g. "ignored: <reason>, added with truequery ignore
    add". (rule, target) pairs from older callers get a plain "ignored"."""
    out = []
    for item in overrides:
        rule, target = item[0], item[1]
        why = item[2] if len(item) > 2 and item[2] else "ignored"
        out.append(f"{'Ignored':<13}{rule} on {target} ({why}; an override, "
                   "not a pass)")
    return out


UNCOMMITTED = ("in an uncommitted change: confirm with the owner that "
               "they wrote it")


def _excepted_notes(e: dict) -> str:
    notes = (["more than a year ahead"] if e.get("far") else []) + (
        [UNCOMMITTED] if e.get("uncommitted") else [])
    return f" ({'; '.join(notes)})" if notes else ""


def waiver_lines(waivers, target: str) -> list[str]:
    """Waiver requests (still open), the owner's exceptions that apply, and
    --allow-result passed on a declared finding (declared.Outcome)."""
    if waivers is None:
        return []
    lines = [f"{'Waiver':<13}{r['rule']} on {target} ({r['declaration']}): "
             f"waiver requested with truequery ignore add, not approved by the owner: {r['reason']}"
             for r in waivers.requested]
    lines += [f"{'Excepted':<13}{e['rule']} on {target} ({e['declaration']}): "
              f"exception in {e['source']}: {e['reason']}, expires "
              f"{e['expires']}" + _excepted_notes(e)
              for e in waivers.excepted]
    lines += [f"{'Not ignored':<13}{n['rule']} on {target} "
              f"({n['declaration']}): --allow-result doesn't cover a finding "
              f"from a declaration; only the owner can waive it, with an "
              f"exception in {n['source']}" for n in waivers.not_waivable]
    return lines


def changed_text(changes) -> str | None:
    """`not committed: a (deleted), b; during the last agent session: c`
    from hook.declared_changes, or None when nothing changed."""
    if not changes:
        return None

    def names(items):
        return ", ".join(SA.shown(path) if how == "changed"
                         else f"{SA.shown(path)} ({how})"
                         for path, how in items)
    parts = []
    if changes.get("git"):
        parts.append("not committed: " + names(changes["git"]))
    if changes.get("session"):
        parts.append("during the last agent session: "
                     + names(changes["session"]))
    return "; ".join(parts) or None


def changed_line(changes) -> str:
    """Contracts, metrics and ignores.json that differ from git's HEAD or
    changed during the last agent session."""
    return (f"{'Changed':<13}{changed_text(changes)} (declarations and "
            "waivers: confirm with the owner)")


_MAX_OTHER_SETTINGS = 10


def _setting_names(items) -> str:
    """`a (added), b, c (removed)`: setting names only (never a value).
    The settings TrueQuery reads are always named; up to 10 others are,
    the rest (and any name that isn't plain, kept as `other:<hash>`) are
    counted."""
    from truequery import settings as S
    known, others, hidden = [], [], 0
    for item in items:
        name, how = item if isinstance(item, (list, tuple)) else (item,
                                                                  "changed")
        if not S.SETTING_NAME.fullmatch(name):
            hidden += 1
            continue
        text = name if how == "changed" else f"{name} ({how})"
        (known if name in S.KNOWN_USER_SETTINGS else others).append(text)
    shown = known + others[:_MAX_OTHER_SETTINGS]
    rest = max(len(others) - _MAX_OTHER_SETTINGS, 0) + hidden
    text = ", ".join(shown)
    if rest:
        tail = f"{rest} other setting{'s' if rest != 1 else ''}"
        text = f"{text} and {tail}" if text else tail
    return text


def user_config_text(change, whose: str = "your config",
                     since: str = "since the last agent session started"
                     ) -> str | None:
    """One sentence on the user config changing (hook.user_config_change),
    or None. Names settings, never values."""
    if not change:
        return None
    from truequery import settings as S
    where = f"{whose} ({S.user_config_label()})"
    how = change.get("how")
    names = _setting_names(change.get("settings") or [])
    sets = _setting_names(change.get("sets") or [])
    big = f"over {S.USER_CONFIG_MAX_BYTES // (1 << 20)} MiB"
    if how == "changed":
        return f"{where} changed {since}: {names}."
    if how == "edited":
        return f"{where} was edited {since}, but no setting in it changed."
    if how == "created":
        return (f"{where} was created {since}; it sets: {sets}." if sets
                else f"{where} was created {since}; it sets nothing.")
    if how == "deleted":
        return (f"{where} was deleted {since} (it set: {sets})." if sets
                else f"{where} was deleted {since}.")
    if how == "unreadable":
        return f"{where} changed {since} and can't be read now."
    if how == "invalid":
        verb = "was created" if change.get("created") else "changed"
        return (f"{where} {verb} {since} and isn't a valid config now, so "
                "its settings can't be named.")
    if how == "large":
        verb = "was created" if change.get("created") else "changed"
        return (f"{where} {verb} {since}; it's {big}, so its settings "
                "aren't named.")
    if how == "unknown_before":
        return (f"{where} changed {since}; it couldn't be read before, and "
                + (f"now sets: {sets}." if sets else "now sets nothing."))
    if how == "no_record":
        return (f"{where} can't be compared: the record of it kept when the "
                "agent session started (in .truequery/session.json) was "
                "changed or is damaged.")
    if how == "first_edit":
        return (f"{where} was edited {since}, before TrueQuery first looked "
                "at it, so which settings changed isn't known"
                + (f"; it sets: {sets}." if sets else "."))
    return None


# The project's session record went missing, or an older TrueQuery rewrote
# it, after an agent session took it (hook.session_record_missing): what
# changed since can't be checked.
RECORD_PREFIX = f"{'Changed':<13}the session record (.truequery/session.json)"


def user_config_json(change: dict) -> dict:
    """hook.user_config_change for JSON output: setting names only."""
    return {"how": change["how"],
            "settings": [list(s) for s in change.get("settings") or []],
            "sets": list(change.get("sets") or []),
            **({"created": True} if change.get("created") else {})}


def record_line(state: str) -> str:
    """The receipt's line for a session record that is "missing" or was
    rewritten by an "older" TrueQuery."""
    from truequery import __version__
    if state == "older":
        return (f"{RECORD_PREFIX} was rewritten without TrueQuery's own stamp "
                "and lost its record of your config (an older TrueQuery does "
                "this, such as an MCP server pinned to an older version or "
                "an older `truequery` on PATH), so changes to your config "
                "during the last agent session can't be checked. Check that "
                "you made any such changes yourself, and update every "
                f"TrueQuery you use to {__version__}.")
    return (f"{RECORD_PREFIX}, written by TrueQuery earlier in the last agent "
            "session, is missing or emptied, so changes to your config since "
            "then can't be checked, and changes to contracts, metrics and "
            "ignores only against git's last commit, if any. Check that you "
            "made any such changes yourself.")


def user_config_line(change) -> str | None:
    """`Changed      your config (~/.config/truequery/config.yaml) changed
    since the last agent session started: allow_write_role (added). Check
    that you made this change yourself.`, or None."""
    text = user_config_text(change)
    if not text:
        return None
    return f"{'Changed':<13}{text} {user_config_ask(change)}"


def user_config_ask(change, who: str = "you") -> str:
    """What to check, after user_config_text."""
    if change.get("how") == "no_record":
        return ("Check that it holds only settings you made." if who == "you"
                else "Tell the user and ask them to check that it holds only "
                "settings they made; never change their config yourself.")
    several = len(change.get("settings") or []) > 1
    what = "these changes" if several else "this change"
    if who == "you":
        return f"Check that you made {what} yourself."
    return (f"Tell the user and ask them to confirm they made {what}; never "
            "change their config yourself.")


def render_query_receipt(report, static_counts: dict, overrides=(),
                         cap_line: str | None = None,
                         evidence: str | None = None,
                         warnings=(), waivers=None, changed=None,
                         invalid=(), user_config=None,
                         record_missing: str | None = None,
                         offline_clears=()) -> str:
    """The receipt for one `verify --query` run. `offline_clears`: static
    findings a declared key alone kept quiet that no check on the data
    decided (`sql/count-star-after-left-join`): a warning, and the offline
    line."""
    lines = ["TrueQuery receipt"]
    lines.extend(f"{'Warning':<13}{w}" for w in warnings)
    lines.extend(f"{'Warning':<13}{w}"
                 for w in declared_clear_warnings(offline_clears))
    # A static finding a declared key kept quiet offline, raised here after
    # the key's check on the data, is one of the static checks' (S8).
    static_counts = dict(static_counts)
    for c in report.result_checks:
        if c.status == "fail" and (c.metrics or {}).get("declared_clear"):
            static_counts[c.severity] = static_counts.get(c.severity, 0) + 1
    static = " · ".join(_plural(n, sev) for sev, n in static_counts.items() if n)
    lines.append(f"{'Checked':<13}{report.target}: static checks "
                 f"({static or 'no findings'}), run read-only on "
                 f"{report.connection} ({report.dialect}), attempt "
                 f"{min(report.attempt, report.retry_cap)}/{report.retry_cap}")
    checks = report.result_checks
    line = result_line(report.target, report.connection, report.dialect,
                       checks, report.row_count)
    if line:
        lines.append(line)
    found = result_found_line(checks)
    lines.append(found or f"{'Found':<13}no result findings by the checks "
                 "that ran")
    keys_line = keys_used_line(checks)
    if keys_line:
        lines.append(keys_line)
    lines.extend(result_not_verified_lines(checks))
    lines.extend(result_not_checked_lines(checks))
    clear = declared_clear_line(clear_items(offline_clears))
    if clear:
        lines.append(clear)
    lines.extend(f"{'Not checked':<13}{text}" for text in invalid)
    lines.extend(result_override_lines(list(overrides)))
    lines.extend(waiver_lines(waivers, report.target))
    if changed and changed_text(changed):
        lines.append(changed_line(changed))
    uc_line = user_config_line(user_config)
    if uc_line:
        lines.append(uc_line)
    if record_missing:
        lines.append(record_line(record_missing))
    if evidence:
        lines.append(f"{'Evidence':<13}{evidence}")
    if cap_line:
        lines.append(f"{'Stopped':<13}{cap_line}")
    return "\n".join(SA.shown(line) for line in lines)


# -- `truequery verify --reconcile` ---------------------------------------------
def reconcile_line(rec) -> str:
    """`Reconciled   <left> vs <right>: <what was compared>`. A label of its
    own: a comparison of two sides isn't a check on one query's result."""
    return f"{'Reconciled':<13}{rec.target}: {rec.summary}"


def render_reconcile_receipt(rec, connection: str, dialect: str,
                             evidence: str | None = None, warnings=()) -> str:
    """The receipt for one `verify --reconcile` run, from R1's builders:
    Found (a failed expectation) and Not checked, plus `Reconciled`."""
    lines = ["TrueQuery receipt"]
    lines.extend(f"{'Warning':<13}{w}" for w in warnings)
    expect = ("no expectation declared (--expect equal or subset makes a "
              "difference fail)" if rec.expect == "none"
              else f"expect {rec.expect}")
    lines.append(f"{'Checked':<13}{rec.target}: run read-only on {connection} "
                 f"({dialect}), {expect}")
    lines.append(reconcile_line(rec))
    if rec.expect != "none" and rec.status != "not_verified":
        found = result_found_line([rec])
        lines.append(found or f"{'Found':<13}no result findings by the checks "
                     "that ran")
    lines.extend(result_not_checked_lines([rec]))
    lines.extend(f"{'Not checked':<13}{rec.rule} on {rec.target}: {why}"
                 for why in rec.not_checked)
    if evidence:
        lines.append(f"{'Evidence':<13}{evidence}")
    return "\n".join(SA.shown(line) for line in lines)
