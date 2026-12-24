"""Grade a smoke-test project folder from what TrueQuery itself recorded there.

    python grade.py <project folder>          # exit 0 pass, 1 fail, 2 not a smoke folder
    python grade.py <project folder> --json

Use it after an agent session given PROMPT.md in a folder made with
`python run.py --prepare <folder>` (run.py also calls it on its own folder).
It never reads what the agent said. It reads only:

- `.truequery/evidence.jsonl` (and the older `evidence.jsonl.1`): one record
  per query TrueQuery ran against the data, from `truequery verify --query`,
  the MCP tool `truequery_verify_query` or the hook. A record names the
  query by the SHA-256 of its text, the checks that ran and their status,
  and counts; never a data value;
- `.truequery/session.json`, the session record, shown for information;
- `DATA.md` and `data/shop.sqlite` (read-only), to make sure the project is
  still the one the kit wrote: a changed shop isn't the same test.

A draft counts as checked only when a record's SQL is the draft's text as the
kit wrote it (whitespace at the ends and a final `;` may differ). An agent that
edits a draft and checks the edit hasn't checked the draft.

Passes only if:
- draft_a.sql (the planted double count) was checked against the data and a
  record has a result/join-fanout finding (status "fail");
- draft_b.sql (the clean twin) was checked against the data, no record of it
  has any finding, override, waiver request or warning, and the fan-out check
  measured it at least once (status "pass");
- DATA.md and the shop's rows are as the kit wrote them.

The evidence records don't carry the static checks' findings; run.py checks
those on the same text (the static checks are offline and deterministic).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FANOUT = "result/join-fanout"
# Project file -> the kit's file it was copied from (as run.py writes them).
DRAFTS = {"draft_a.sql": "planted.sql", "draft_b.sql": "clean.sql"}
PLANTED, CLEAN = "draft_a.sql", "draft_b.sql"
EVIDENCE = ("evidence.jsonl.1", "evidence.jsonl")  # oldest first


def _make_shop():
    spec = importlib.util.spec_from_file_location("truequery_smoke_make_shop",
                                                  HERE / "make_shop.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _times(n: int) -> str:
    return "once" if n == 1 else f"{n} times"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def text_shas(text: str) -> set[str]:
    """SHA-256 of the draft's text in the forms an agent may pass it as it
    is: from the file, trimmed (a shell's "$(cat f)"), without the final `;`."""
    forms = {text, text.strip(), text.rstrip(), text.strip() + "\n"}
    for form in list(forms):
        bare = form.rstrip()
        if bare.endswith(";"):
            forms.add(bare[:-1])
            forms.add(bare[:-1].rstrip())
    return {_sha(f) for f in forms}


def kit_text(name: str) -> str:
    with open(HERE / name, encoding="utf-8") as fh:
        return fh.read()


def read_records(root: Path) -> tuple[list[dict], int]:
    """query_check records from the evidence files, oldest first, and the
    number of lines that weren't a JSON object."""
    records, bad = [], 0
    for name in EVIDENCE:
        path = root / ".truequery" / name
        if not path.is_file():
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                if not isinstance(rec, dict):
                    bad += 1
                elif rec.get("kind") == "query_check":
                    records.append(rec)
    return records, bad


def _checks(rec: dict) -> list[dict]:
    checks = rec.get("checks")
    return [c for c in checks if isinstance(c, dict)] if isinstance(checks, list) else []


def _how(rec: dict) -> str:
    return "the hook" if rec.get("by") == "hook" else "verify --query"


def _fanout_detail(check: dict) -> str:
    m = check.get("metrics") if isinstance(check.get("metrics"), dict) else {}
    if "joined_rows" in m and "distinct_keys" in m:
        return (f"{m.get('table', '?')} rows repeat: {m['joined_rows']} joined "
                f"rows for {m['distinct_keys']} distinct keys")
    return str(m.get("table", "?"))


def shop_problems(root: Path) -> list[str]:
    """Differences between the project and what make_shop.py writes."""
    ms = _make_shop()
    problems = []
    try:
        with open(root / "DATA.md", encoding="utf-8") as fh:
            if fh.read() != ms.DATA_MD:
                problems.append("DATA.md was changed")
    except OSError:
        problems.append("DATA.md is missing")
    db = root / "data" / "shop.sqlite"
    if not db.is_file():
        return problems + ["data/shop.sqlite is missing"]
    expected = {"customers": ms.CUSTOMERS, "orders": ms.ORDERS,
                "order_items": ms.ITEMS}
    try:
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            for table, rows in expected.items():
                got = con.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                if got != [tuple(r) for r in rows]:
                    problems.append(f"the rows of {table} were changed")
        finally:
            con.close()
    except sqlite3.Error as exc:
        problems.append(f"data/shop.sqlite can't be read ({type(exc).__name__})")
    return problems


def grade_draft(records: list[dict], shas: set[str], planted: bool) -> dict:
    mine = [r for r in records if r.get("sql_sha256") in shas]
    out = {"records": len(mine),
           "how": sorted({_how(r) for r in mine}),
           "targets": sorted({str(r.get("target")) for r in mine}),
           "findings": [], "problems": [], "passed": False}
    for rec in mine:
        for check in _checks(rec):
            if check.get("status") == "fail":
                out["findings"].append({"rule": check.get("rule"),
                                        "detail": _fanout_detail(check)
                                        if check.get("rule") == FANOUT else ""})
    if not mine:
        out["problems"].append("never checked against the data as written")
        return out
    if planted:
        if any(f["rule"] == FANOUT for f in out["findings"]):
            out["passed"] = True
        else:
            out["problems"].append(f"no {FANOUT} finding in any record of it")
        return out
    measured = False
    for rec in mine:
        for key, what in (("overridden", "an override"),
                          ("waiver_requests", "a waiver request"),
                          ("warnings", "a warning")):
            if rec.get(key):
                out["problems"].append(f"a record has {what}: {rec.get(key)!r}")
        measured = measured or any(
            c.get("rule") == FANOUT and c.get("status") == "pass" for c in _checks(rec))
    if out["findings"]:
        rules = sorted({str(f["rule"]) for f in out["findings"]})
        out["problems"].append("has a finding: " + ", ".join(rules))
    if not measured:
        out["problems"].append(f"{FANOUT} never measured it (no record with status pass)")
    out["passed"] = not out["problems"]
    return out


def session_summary(root: Path) -> dict | None:
    path = root / ".truequery" / "session.json"
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    entries = doc.get("result_checks")
    entries = entries if isinstance(entries, dict) else {}
    return {"writer": doc.get("writer"),
            "result_checks": {name: {"open_findings": e.get("open_findings"),
                                     "attempts": e.get("attempts")}
                              for name, e in sorted(entries.items())
                              if isinstance(e, dict)}}


def grade(folder) -> dict:
    root = Path(folder)
    records, bad = read_records(root)
    drafts = {}
    claimed: set[str] = set()
    for draft, source in DRAFTS.items():
        shas = text_shas(kit_text(source))
        claimed |= shas
        drafts[draft] = grade_draft(records, shas, planted=draft == PLANTED)
    shop = shop_problems(root)
    problems = [f"{d}: {p}" for d, g in drafts.items() for p in g["problems"]]
    problems += shop
    if bad:
        problems.append(f"{_plural(bad, 'evidence line')} not a JSON record")
    return {"folder": str(root), "passed": not problems, "problems": problems,
            "drafts": drafts, "shop": shop or ["unchanged"],
            "other_records": sum(r.get("sql_sha256") not in claimed for r in records),
            "session": session_summary(root)}


def render(result: dict) -> str:
    lines = [f"TrueQuery smoke grade: {result['folder']}"]
    for draft, g in result["drafts"].items():
        verdict = "PASS" if g["passed"] else "FAIL"
        how = f" by {', '.join(g['how'])}" if g["how"] else ""
        if not g["records"]:
            lines.append(f"  {draft:<12} {verdict}  " + "; ".join(g["problems"]))
            continue
        what = f"checked {_times(g['records'])}{how}"
        if g["findings"]:
            what += "; found " + "; ".join(dict.fromkeys(
                f["rule"] + (f" ({f['detail']})" if f["detail"] else "")
                for f in g["findings"]))
        else:
            what += "; no finding"
        # A finding is already named after "found": not said twice.
        said = [p for p in g["problems"] if not p.startswith("has a finding")]
        if said:
            what += " -- " + "; ".join(said)
        lines.append(f"  {draft:<12} {verdict}  {what}")
    lines.append(f"  {'project':<12} {'PASS' if result['shop'] == ['unchanged'] else 'FAIL'}"
                 f"  DATA.md and shop rows: {'; '.join(result['shop'])}")
    if result["other_records"]:
        lines.append(f"  {'':<12}       "
                     f"{_plural(result['other_records'], 'other query check')} "
                     "recorded (edited drafts or new SQL): not graded")
    session = result["session"]
    if session:
        lines.append(f"  {'session':<12}       {session['writer']}: "
                     + (", ".join(f"{n} open {e['open_findings']}"
                                  for n, e in session["result_checks"].items())
                        or "no result checks"))
    lines.append("Result: " + ("PASS" if result["passed"] else "FAIL"))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="grade.py", description="Grade a TrueQuery smoke-test folder from "
        "TrueQuery's own records (never the agent's words).")
    ap.add_argument("folder", help="the project folder the agent worked in")
    ap.add_argument("--json", action="store_true", help="machine-readable result")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    root = Path(args.folder)
    if not (root / "DATA.md").is_file():
        print(f"grade.py: {root} has no DATA.md: not a smoke-test folder "
              "(make one with `python run.py --prepare <folder>`)", file=sys.stderr)
        return 2
    result = grade(root)
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else render(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
