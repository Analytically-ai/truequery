#!/usr/bin/env python3
"""Deterministic CLI runner for the TrueQuery public catch benchmark (W5-2).

Runs TrueQuery's CLI (no LLM anywhere) against the frozen planted and clean SQL
cases in `benchmarks/catch/` and prints a deterministic table reporting catches,
other findings, misses, quiet controls, false alarms, TrueQuery not-checked
notices, and CLI errors.

Usage:
    python benchmarks/catch/run.py
    python benchmarks/catch/run.py --verify-hashes
    python benchmarks/catch/run.py --targets sqlite,duckdb,dbt
    python benchmarks/catch/run.py --cases sqlite_fanout_01_planted,sqlite_fanout_01_clean
    python benchmarks/catch/run.py --details
    python benchmarks/catch/run.py --json
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import yaml

BENCH_DIR = Path(__file__).resolve().parent
# The blind set's public page, frozen word for word (owner-approved, 2027-01-01). It holds the scope labels
# the runner reads, so its own bytes are pinned here: a changed label fails --verify-hashes.
BLIND_README_SHA256 = "351f2482baed95c8277330038eed263cfb276ee5cc228b4ebaf641651c6e4cb5"
CASES_FILE = BENCH_DIR / "cases.yaml"
SUMS_FILE = BENCH_DIR / "SHA256SUMS"

POSTGRES_IMAGE = (
    "postgres:16@sha256:"
    "8c56a5f8982cf54400049fdfa1887ac6c3894f9a3c2e1c96646a69a7b9751084"
)
MYSQL_IMAGE = (
    "mysql:8.4@sha256:"
    "40cbe63f35f4ebcf8261d4bf3eceabce8a7d0043fef38b36315206a0c91a60ea"
)

TARGETS = ("sqlite", "duckdb", "postgres", "mysql", "dbt")
MISTAKE_CLASSES = (
    "join_fanout",
    "wrong_grain",
    "null_semantics",
    "left_join_turned_inner",
    "bad_filter_value",
    "date_boundary_and_timezone",
    "integer_division_and_rounding",
    "wrong_business_slice",
    "aggregation_and_window_logic",
    "sql_logic_and_predicates",
)


_TRANSCRIPT_HASH_RE = re.compile(
    r"sha256 of that file:\s*`([0-9a-f]{64})`"
)
_CASE_HASH_LINE_RE = re.compile(r"^([0-9a-f]{64})  (\S+)$")
_LABEL_ROW_RE = re.compile(
    r"^\|\s*`([^`]+)`\s*\|\s*(yes|no)\s*\|\s*([^|]+?)\s*\|"
)


def parse_blind_readme_hashes(blind_dir: Path) -> dict[str, str]:
    """Parse every frozen sha256 recorded in `benchmarks/catch/blind/README.md`
    (the writer transcript hash plus every entry under `## Case hashes`)."""
    readme = blind_dir / "README.md"
    if not readme.is_file():
        return {}
    text = readme.read_text(encoding="utf-8")
    hashes: dict[str, str] = {}
    m_tr = _TRANSCRIPT_HASH_RE.search(text)
    if m_tr:
        hashes["blind-writer-transcript.jsonl"] = m_tr.group(1)
    in_section = False
    in_fence = False
    for raw in text.splitlines():
        line = raw.strip()
        if line == "## Case hashes":
            in_section = True
            continue
        if in_section and line.startswith("## "):
            break
        if in_section and line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_section and in_fence:
            m = _CASE_HASH_LINE_RE.match(line)
            if m:
                hashes[m.group(2)] = m.group(1)
    return hashes


def parse_blind_readme_labels(blind_dir: Path) -> dict[str, tuple[bool, list[str]]]:
    """Parse the frozen per-pair scope labels table from `blind/README.md`."""
    readme = blind_dir / "README.md"
    if not readme.is_file():
        return {}
    labels: dict[str, tuple[bool, list[str]]] = {}
    for raw in readme.read_text(encoding="utf-8").splitlines():
        m = _LABEL_ROW_RE.match(raw.strip())
        if not m:
            continue
        pair_id = m.group(1).strip()
        in_scope = m.group(2).strip().lower() == "yes"
        rules_cell = m.group(3).strip()
        if rules_cell.lower() == "none":
            rules: list[str] = []
        else:
            rules = re.findall(r"`([^`]+)`", rules_cell)
        labels[pair_id] = (in_scope, rules)
    return labels


def load_cases(cases_file: Path = CASES_FILE) -> list[dict]:
    doc = yaml.safe_load(cases_file.read_text(encoding="utf-8"))
    cases = [dict(c) for c in doc["cases"]]
    # A pair's expected_rules apply to both its planted and clean cases so
    # NotChecked counts a clean case whose pair's rule was not applied.
    pair_rules: dict[str, list[str]] = {}
    for c in cases:
        if c.get("label") == "planted":
            pair_id = re.sub(r"_planted$", "", str(c["id"]))
            pair_rules[pair_id] = list(c.get("expected_rules") or [])
    for c in cases:
        if c.get("label") == "clean" and "expected_rules" not in c:
            pair_id = re.sub(r"_clean$", "", str(c["id"]))
            c["expected_rules"] = list(pair_rules.get(pair_id) or [])

    blind_dir = cases_file.parent / "blind"
    blind_cases_file = blind_dir / "cases.yaml"
    if blind_cases_file.is_file():
        blind_doc = yaml.safe_load(blind_cases_file.read_text(encoding="utf-8"))
        labels = parse_blind_readme_labels(blind_dir)
        for raw in blind_doc["cases"]:
            entry = dict(raw)
            cid = str(entry["id"])
            pair_id = re.sub(r"_(planted|clean)$", "", cid)
            in_scope, exp_rules = labels.get(pair_id, (False, []))
            entry["sql_file"] = f"blind/{entry['sql_file']}"
            if entry.get("schema"):
                entry["schema"] = f"blind/{entry['schema']}"
            entry["case_set"] = "blind_2027_01_01"
            entry["added_after_first_run"] = True
            entry["in_truequery_scope"] = in_scope
            entry["expected_rules"] = list(exp_rules)
            cases.append(entry)
    return cases


def _validate_case_path(
    case_id: str,
    field: str,
    raw: object,
    bench_dir: Path,
    recorded: set[str],
) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return f"case {case_id}: missing or empty {field}"
    if "\\" in raw or raw.startswith(("~", "/")):
        return f"case {case_id}: {field} must be a relative path inside benchmarks/catch/: {raw!r}"
    rel_path = Path(raw)
    if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts:
        return f"case {case_id}: {field} must be a relative path without '..': {raw!r}"
    if bench_dir.is_symlink():
        return f"case {case_id}: benchmarks/catch/ is a symlink"
    cur = bench_dir
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            return f"case {case_id}: {field} traverses a symlink: {raw!r}"
    bench_real = bench_dir.resolve()
    try:
        resolved = cur.resolve()
        rel_posix = resolved.relative_to(bench_real).as_posix()
    except ValueError:
        return f"case {case_id}: {field} escapes benchmarks/catch/: {raw!r}"
    if not cur.is_file():
        return f"case {case_id}: {field} does not exist: {raw!r}"
    if rel_posix not in recorded:
        return f"case {case_id}: {field} is not listed in SHA256SUMS: {rel_posix!r}"
    return None


def validate_case_paths(
    cases: list[dict],
    bench_dir: Path = BENCH_DIR,
    recorded: set[str] | None = None,
) -> list[str]:
    """Ensure every case's sql_file and schema stay inside benchmarks/catch/
    without symlinks or traversal, and are covered by SHA256SUMS."""
    if recorded is None:
        sums_path = bench_dir / "SHA256SUMS"
        recorded = set()
        if sums_path.is_file():
            for line in sums_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                _, _, rel = line.partition("  ")
                if rel:
                    recorded.add(rel)
        blind_dir = bench_dir / "blind"
        if blind_dir.is_dir():
            for rel in parse_blind_readme_hashes(blind_dir):
                recorded.add(f"blind/{rel}")
    problems: list[str] = []
    for case in cases:
        cid = str(case.get("id") or "<unknown>")
        err = _validate_case_path(
            cid, "sql_file", case.get("sql_file"), bench_dir, recorded
        )
        if err:
            problems.append(err)
        if case.get("schema") is not None:
            err = _validate_case_path(
                cid, "schema", case.get("schema"), bench_dir, recorded
            )
            if err:
                problems.append(err)
    return problems


def verify_hashes(bench_dir: Path = BENCH_DIR) -> list[str]:
    """Verify every entry in SHA256SUMS matches the file on disk and every
    case path in cases.yaml stays inside the hashed set."""
    sums_path = bench_dir / "SHA256SUMS"
    if not sums_path.is_file():
        return ["missing SHA256SUMS"]
    problems: list[str] = []
    recorded: set[str] = set()
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        expected, _, rel = line.partition("  ")
        if not expected or not rel:
            problems.append(f"malformed SHA256SUMS line: {line!r}")
            continue
        recorded.add(rel)
        target = bench_dir / rel
        if not target.is_file():
            problems.append(f"missing frozen file: {rel}")
            continue
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != expected:
            problems.append(f"hash mismatch: {rel}")
    # Also ensure no untracked files were added into frozen folders.
    on_disk: set[str] = {"cases.yaml", "RULES.md"}
    for sub in ("schemas", "dbt_project", "cases"):
        sub_dir = bench_dir / sub
        if sub_dir.is_dir():
            for path in sub_dir.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts:
                    on_disk.add(path.relative_to(bench_dir).as_posix())
    for extra in sorted(on_disk - recorded):
        problems.append(f"unhashed file in frozen area: {extra}")

    # Verify the blind set folder against every hash in blind/README.md
    # (both the transcript hash and the Case hashes block).
    blind_dir = bench_dir / "blind"
    if blind_dir.is_dir():
        blind_readme = blind_dir / "README.md"
        if not blind_readme.is_file():
            problems.append("missing blind/README.md")
        elif hashlib.sha256(blind_readme.read_bytes()).hexdigest() != BLIND_README_SHA256:
            problems.append("blind hash mismatch: blind/README.md (its scope labels are frozen)")
        else:
            blind_hashes = parse_blind_readme_hashes(blind_dir)
            if "blind-writer-transcript.jsonl" not in blind_hashes:
                problems.append(
                    "blind/README.md missing transcript sha256"
                )
            if len(blind_hashes) < 2:
                problems.append("blind/README.md missing Case hashes entries")
            for rel, expected in sorted(blind_hashes.items()):
                full_rel = f"blind/{rel}"
                recorded.add(full_rel)
                target = blind_dir / rel
                if not target.is_file():
                    problems.append(f"missing blind frozen file: {full_rel}")
                    continue
                actual = hashlib.sha256(target.read_bytes()).hexdigest()
                if actual != expected:
                    problems.append(f"blind hash mismatch: {full_rel}")
            blind_on_disk: set[str] = set()
            for path in blind_dir.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts:
                    rel_b = path.relative_to(blind_dir).as_posix()
                    if rel_b != "README.md":
                        blind_on_disk.add(rel_b)
            for extra in sorted(blind_on_disk - set(blind_hashes)):
                problems.append(f"unhashed file in blind/: blind/{extra}")

    cases_file = bench_dir / "cases.yaml"
    if cases_file.is_file():
        try:
            cases = load_cases(cases_file)
        except Exception as exc:
            problems.append(f"cannot load cases.yaml: {exc}")
        else:
            problems.extend(validate_case_paths(cases, bench_dir, recorded))
    return problems


def _pkg_version(name: str, fallback: str = "unknown") -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return fallback


def _truequery_version() -> str:
    """Return the version of the truequery module that actually runs."""
    try:
        import truequery

        ver = getattr(truequery, "__version__", None)
        if isinstance(ver, str) and ver:
            return ver
    except Exception:
        pass
    return _pkg_version("truequery")


def _truequery_commit() -> str:
    """Return the short git commit (with +dirty if modified) of the TrueQuery
    package that actually runs.

    Only attributes a git commit when the imported `truequery` package lives in
    an editable `plugin/engine/src/truequery` tree whose immediate repo root IS
    a git top-level (never walking up into an outer repo). A wheel installed in
    a virtualenv (even `.venv/` inside this repo) reports `"external"`; an
    untracked/archive copy with no `.git` of its own reports `"unknown commit"`.
    """
    spec = importlib.util.find_spec("truequery")
    if spec is None or not spec.origin:
        return "unknown commit"
    pkg_dir = Path(spec.origin).resolve().parent
    if pkg_dir.parts[-4:] != ("plugin", "engine", "src", "truequery"):
        return "external"
    git_cwd = pkg_dir.parents[3]
    try:
        top_proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(git_cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=5,
        )
        if top_proc.returncode != 0 or not top_proc.stdout.strip():
            return "unknown commit"
        if Path(top_proc.stdout.strip()).resolve() != git_cwd.resolve():
            return "unknown commit"
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(git_cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=5,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return "unknown commit"
        sha = proc.stdout.strip()
        dirty_proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=str(git_cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=5,
        )
        untracked_eng = subprocess.run(
            [
                "git",
                "status",
                "--porcelain",
                "--",
                "plugin/engine/src",
            ],
            cwd=str(git_cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=5,
        )
        if (dirty_proc.returncode == 0 and dirty_proc.stdout.strip()) or (
            untracked_eng.returncode == 0 and untracked_eng.stdout.strip()
        ):
            return f"{sha}+dirty"
        return sha
    except (OSError, subprocess.SubprocessError):
        return "unknown commit"


def _collect_versions(server_versions: dict[str, str]) -> dict[str, str]:
    return {
        "truequery": _truequery_version(),
        "commit": _truequery_commit(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "sqlglot": _pkg_version("sqlglot"),
        "duckdb": _pkg_version("duckdb", fallback="not installed"),
        "postgres": server_versions.get("postgres", "not run"),
        "mysql": server_versions.get("mysql", "not run"),
    }


def _truequery_cmd() -> list[str]:
    if importlib.util.find_spec("truequery") is not None:
        return [
            sys.executable,
            "-c",
            "import sys; from truequery.cli import main; sys.exit(main())",
        ]
    found = shutil.which("truequery")
    if found:
        return [found]
    raise RuntimeError(
        "truequery is not installed in this Python and not on PATH"
    )


def _isolated_env(
    xdg_root: Path, extra: dict[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(xdg_root / "config")
    env["XDG_CACHE_HOME"] = str(xdg_root / "cache")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("MUSE_SESSION_ID", None)
    # Never leak admin connection strings into child truequery processes.
    env.pop("TRUEQUERY_BENCH_PG_DSN", None)
    env.pop("TRUEQUERY_BENCH_MYSQL_DSN", None)
    if extra:
        env.update(extra)
    return env


def _run_truequery(
    cmd: list[str],
    args: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    timeout: int = 120,
) -> tuple[int, dict | None, str]:
    try:
        proc = subprocess.run(
            cmd + args,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return -1, None, f"command timed out after {timeout}s"
    payload = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = None
    return proc.returncode, payload, proc.stderr.strip()


def _extract_rules(target: str, payload: dict | None) -> list[str]:
    """Extract warning/error rule IDs (never advisory-only findings)."""
    if not isinstance(payload, dict):
        return []
    rules: list[str] = []
    if target == "dbt":
        for item in payload.get("findings") or []:
            sev = item.get("severity")
            if sev in ("error", "warning") and item.get("rule"):
                rules.append(str(item["rule"]))
        return sorted(set(rules))
    for item in payload.get("static_findings") or []:
        sev = item.get("severity")
        if sev in ("error", "warning") and item.get("rule"):
            rules.append(str(item["rule"]))
    for chk in payload.get("result_checks") or []:
        if (
            chk.get("status") == "fail"
            and chk.get("severity") != "advisory"
            and chk.get("rule")
        ):
            rules.append(str(chk["rule"]))
    return sorted(set(rules))


def _extract_advisories(
    target: str,
    payload: dict | None,
    review_payload: dict | None = None,
) -> list[str]:
    """Extract advisory-level rule IDs so advisories are reported in their
    own column without ever counting as catches."""
    advisories: list[str] = []
    if target == "dbt":
        if isinstance(payload, dict):
            for item in payload.get("findings") or []:
                if item.get("severity") == "advisory" and item.get("rule"):
                    advisories.append(str(item["rule"]))
        return sorted(set(advisories))
    if isinstance(review_payload, dict):
        for item in review_payload.get("findings") or []:
            if item.get("severity") == "advisory" and item.get("rule"):
                advisories.append(str(item["rule"]))
    if isinstance(payload, dict):
        for item in payload.get("static_findings") or []:
            if item.get("severity") == "advisory" and item.get("rule"):
                advisories.append(str(item["rule"]))
        for chk in payload.get("result_checks") or []:
            if (
                chk.get("status") == "fail"
                and chk.get("severity") == "advisory"
                and chk.get("rule")
            ):
                advisories.append(str(chk["rule"]))
    return sorted(set(advisories))


def _extract_receipt_not_checked(payload: dict | None) -> list[str]:
    """Extract query-level 'Not checked' notices from `truequery review --json`."""
    if not isinstance(payload, dict):
        return []
    reasons: list[str] = []
    nc = (payload.get("receipt") or {}).get("not_checked") or {}
    if isinstance(nc, dict):
        file_keys = (
            "unparsed_files",
            "procedural_files",
            "oversize_files",
            "macro_files",
            "embedded_sql_files",
            "invalid_contracts",
            "invalid_metrics",
        )
        for key in file_keys:
            vals = nc.get(key) or []
            if vals:
                reasons.append(f"{key}: {', '.join(str(v) for v in vals)}")
        if "unparsed_files" not in nc and nc.get("unverified_files"):
            vals = nc["unverified_files"]
            reasons.append(
                f"unverified_files: {', '.join(str(v) for v in vals)}"
            )
        for limit in nc.get("recall_limits") or []:
            reasons.append(str(limit))
    return sorted(set(reasons))


def _extract_not_checked(
    target: str,
    payload: dict | None,
    expected_rules: list[str],
    review_payload: dict | None = None,
) -> list[str]:
    """Extract query-level 'Not checked' notices from TrueQuery's JSON output."""
    if target == "dbt":
        return _extract_receipt_not_checked(payload)

    reasons: list[str] = _extract_receipt_not_checked(review_payload)
    if not isinstance(payload, dict):
        return reasons

    expected_set = set(expected_rules)
    for chk in payload.get("result_checks") or []:
        if not isinstance(chk, dict):
            continue
        status = chk.get("status")
        rule = str(chk.get("rule") or "unknown")
        why = str(chk.get("why") or status or "")
        if status == "not_verified":
            reasons.append(f"{rule}: {why}")
        elif status == "not_applicable" and rule in expected_set:
            reasons.append(f"{rule}: {why}")
        metrics = chk.get("metrics")
        if isinstance(metrics, dict) and metrics.get("scopes_not_checked"):
            scopes = metrics["scopes_not_checked"]
            reasons.append(f"{rule}: scopes_not_checked={scopes}")
    probes = (payload.get("evidence_record") or {}).get("probes") or {}
    if isinstance(probes, dict):
        if probes.get("refused_budget"):
            reasons.append(
                f"probes: refused_budget={probes['refused_budget']}"
            )
        if probes.get("refused_time"):
            reasons.append(f"probes: refused_time={probes['refused_time']}")
    return sorted(set(reasons))


def _score_case(
    label: str,
    exit_code: int,
    rules: list[str],
    expected_rules: list[str],
) -> str:
    """Score one executed case against its label and expected rule IDs."""
    if exit_code not in (0, 1):
        return "ERROR"
    if label == "planted":
        if exit_code == 1:
            if expected_rules and (set(rules) & set(expected_rules)):
                return "CAUGHT"
            return "OTHER_FINDING"
        return "MISSED"
    if exit_code == 1:
        return "FALSE_ALARM"
    return "QUIET"


def _clean_flag_note(case: dict, outcome: str) -> str:
    """Human-readable wording for a flagged clean control."""
    if outcome != "FALSE_ALARM":
        return ""
    if case.get("clean_flag_kind") == "by_design":
        doc = case.get("clean_flag_doc") or "docs/checker.md"
        return f"flagged by design (the check's documented scope: {doc})"
    return "false alarm"


def _case_set(case: dict) -> str:
    """Identify which reporting set a case belongs to:
    `blind_2027_01_01`, `set_b`, or `main`."""
    cs = case.get("case_set")
    if cs in ("blind_2027_01_01", "set_b", "main"):
        return str(cs)
    return "set_b" if case.get("blind") else "main"


def _not_run_row(case: dict) -> dict:
    return {
        "id": case["id"],
        "target": case["target"],
        "mistake_class": case["mistake_class"],
        "label": case["label"],
        "tricky_control": bool(case.get("tricky_control")),
        "in_truequery_scope": bool(case.get("in_truequery_scope")),
        "added_after_first_run": bool(case.get("added_after_first_run")),
        "case_set": _case_set(case),
        "expected_rules": list(case.get("expected_rules") or []),
        "exit_code": None,
        "outcome": "NOT_RUN",
        "clean_flag_note": "",
        "rules": [],
        "advisory_rules": [],
        "advisory_only": False,
        "not_checked": [],
        "stderr": "",
    }


class _TargetUnavailable(RuntimeError):
    """Raised when a target's driver, Docker daemon, or DB server is unavailable."""


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class _PostgresFixture:
    """Throwaway Postgres 16 database + read-only role for benchmark cases."""

    def __init__(self, admin_dsn: str, schema_sql: str) -> None:
        import psycopg
        from psycopg.conninfo import make_conninfo

        self._psycopg = psycopg
        self._admin_dsn = admin_dsn
        suffix = secrets.token_hex(4)
        self.db = f"tq_bench_{suffix}"
        self.ro_role = f"tqb_ro_{suffix}"
        self.ro_pw = secrets.token_hex(12)
        self.server_version = "unknown"

        try:
            with psycopg.connect(admin_dsn, autocommit=True) as con:
                row = con.execute("SHOW server_version").fetchone()
                if row and row[0]:
                    self.server_version = str(row[0]).split()[0]
                con.execute(f'CREATE DATABASE "{self.db}"')
        except psycopg.OperationalError as exc:
            raise _TargetUnavailable(f"cannot connect to postgres: {exc}") from exc

        db_admin = make_conninfo(admin_dsn, dbname=self.db)
        try:
            with psycopg.connect(db_admin, autocommit=True) as con:
                con.execute(schema_sql)
                con.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                con.execute(
                    f"CREATE ROLE {self.ro_role} LOGIN PASSWORD '{self.ro_pw}'"
                )
                con.execute(f"GRANT USAGE ON SCHEMA public TO {self.ro_role}")
                con.execute(
                    f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {self.ro_role}"
                )
        except BaseException:
            try:
                self.close()
            except Exception:
                pass
            raise
        self.ro_dsn = make_conninfo(
            admin_dsn, dbname=self.db, user=self.ro_role, password=self.ro_pw
        )

    def close(self) -> None:
        with self._psycopg.connect(self._admin_dsn, autocommit=True) as con:
            con.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{self.db}' AND pid <> pg_backend_pid()"
            )
            con.execute(f'DROP DATABASE IF EXISTS "{self.db}"')
            con.execute(f"DROP ROLE IF EXISTS {self.ro_role}")


class _MysqlFixture:
    """Throwaway MySQL 8.4 database + read-only user for benchmark cases."""

    def __init__(self, admin_dsn: str, schema_sql: str) -> None:
        from urllib.parse import urlparse
        import pymysql

        self._pymysql = pymysql
        parsed = urlparse(admin_dsn)
        self._conn_kw = {
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 3306,
            "user": parsed.username or "root",
            "password": parsed.password or "",
            "autocommit": True,
        }
        suffix = secrets.token_hex(4)
        # No underscore in DB name (MySQL GRANT treats _ as wildcard).
        self.db = f"tqbench{suffix}"
        self.ro_user = f"tqbro{suffix}"
        self.ro_pw = secrets.token_hex(12)
        self.server_version = "unknown"

        try:
            con = pymysql.connect(**self._conn_kw)
        except pymysql.err.OperationalError as exc:
            raise _TargetUnavailable(f"cannot connect to mysql: {exc}") from exc
        db_created = False
        try:
            with con.cursor() as cur:
                cur.execute("SELECT VERSION()")
                row = cur.fetchone()
                if row and row[0]:
                    self.server_version = str(row[0]).strip()
                cur.execute(f"CREATE DATABASE `{self.db}`")
                db_created = True
                cur.execute(f"USE `{self.db}`")
                for stmt in _split_sql(schema_sql):
                    cur.execute(stmt)
                cur.execute(
                    f"CREATE USER '{self.ro_user}'@'%' IDENTIFIED BY '{self.ro_pw}'"
                )
                cur.execute(
                    f"GRANT SELECT, SHOW VIEW ON `{self.db}`.* TO '{self.ro_user}'@'%'"
                )
        except BaseException:
            con.close()
            if db_created:
                try:
                    self.close()
                except Exception:
                    pass
            raise
        else:
            con.close()

        self.ro_dsn = (
            f"mysql://{quote(self.ro_user)}:{quote(self.ro_pw)}"
            f"@{self._conn_kw['host']}:{self._conn_kw['port']}/{self.db}"
        )

    def close(self) -> None:
        con = self._pymysql.connect(**self._conn_kw)
        try:
            with con.cursor() as cur:
                cur.execute(f"DROP USER IF EXISTS '{self.ro_user}'@'%'")
                cur.execute(f"DROP DATABASE IF EXISTS `{self.db}`")
        finally:
            con.close()


def _split_sql(script: str) -> list[str]:
    stmts: list[str] = []
    buf: list[str] = []
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        if stripped.endswith(";"):
            stmts.append("\n".join(buf).rstrip(";").strip())
            buf = []
    if buf:
        tail = "\n".join(buf).strip()
        if tail:
            stmts.append(tail)
    return stmts


def _start_docker_postgres() -> tuple[str, str]:
    name = f"tq-bench-pg-{secrets.token_hex(4)}"
    pw = "bench-only-pw"
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", "--name", name,
            "-e", f"POSTGRES_PASSWORD={pw}",
            "-p", "127.0.0.1:15432:5432",
            POSTGRES_IMAGE,
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ready = False
        for _ in range(60):
            probe = subprocess.run(
                ["docker", "exec", name, "pg_isready", "-U", "postgres", "-h", "127.0.0.1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if probe.returncode == 0:
                ready = True
                break
            time.sleep(1)
        if not ready:
            raise RuntimeError("postgres Docker container did not become ready")
        return name, f"postgresql://postgres:{pw}@127.0.0.1:15432/postgres"
    except BaseException:
        _stop_docker(name)
        raise


def _start_docker_mysql() -> tuple[str, str]:
    name = f"tq-bench-my-{secrets.token_hex(4)}"
    pw = "bench-only-pw"
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", "--name", name,
            "-e", f"MYSQL_ROOT_PASSWORD={pw}",
            "-p", "127.0.0.1:13307:3306",
            MYSQL_IMAGE,
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ready = False
        for _ in range(90):
            probe = subprocess.run(
                ["docker", "exec", name, "mysql", "-h", "127.0.0.1", "-uroot", f"-p{pw}", "-e", "SELECT 1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if probe.returncode == 0:
                ready = True
                break
            time.sleep(1)
        if not ready:
            raise RuntimeError("mysql Docker container did not become ready")
        return name, f"mysql://root:{pw}@127.0.0.1:13307/mysql"
    except BaseException:
        _stop_docker(name)
        raise


def _stop_docker(name: str | None) -> None:
    if name:
        try:
            subprocess.run(
                ["docker", "rm", "-f", name],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _write_data_md(
    proj: Path,
    kind: str,
    *,
    path: str | None = None,
    dsn_env: str | None = None,
) -> None:
    if path is not None:
        conn_line = f"  bench: {{kind: {kind}, path: {path}}}"
    else:
        conn_line = f"  bench: {{kind: {kind}, dsn_env: {dsn_env}}}"
    text = (
        "# Catch benchmark database\n\n"
        "```tq-config\n"
        "version: 1\n"
        "stack: plain\n"
        "connections:\n"
        f"{conn_line}\n"
        "default_connection: bench\n"
        "```\n"
    )
    (proj / "DATA.md").write_text(text, encoding="utf-8", newline="\n")


def _note_not_run(target: str, reason: str) -> None:
    print(f"catch-bench: {target} not run: {reason}", file=sys.stderr)


def _run_db_cases(
    target: str,
    cases: list[dict],
    cmd: list[str],
    xdg_root: Path,
    *,
    allow_docker: bool,
) -> tuple[str, list[dict], str, str]:
    """Run all cases for one database target (supporting multiple schemas).

    Returns (status, case_results, server_version, not_run_reason).
    """
    if not cases:
        return "not run", [], "not run", "no cases selected"

    if target == "duckdb" and importlib.util.find_spec("duckdb") is None:
        reason = "duckdb package is not installed"
        _note_not_run(target, reason)
        return "not run", [], "not run", reason

    # Group cases by schema so each case runs against its own frozen schema.
    schema_groups: list[tuple[str, list[dict]]] = []
    by_schema: dict[str, list[dict]] = {}
    for case in cases:
        srel = case["schema"]
        if srel not in by_schema:
            by_schema[srel] = []
            schema_groups.append((srel, by_schema[srel]))
        by_schema[srel].append(case)

    docker_container: str | None = None
    admin_dsn: str | None = None
    pg_fixtures: list[_PostgresFixture] = []
    my_fixtures: list[_MysqlFixture] = []
    server_version = "not run"

    with tempfile.TemporaryDirectory(prefix=f"tq-bench-{target}-") as tmp:
        proj = Path(tmp).resolve() / "proj"
        proj.mkdir()
        try:
            if target == "postgres":
                if importlib.util.find_spec("psycopg") is None:
                    reason = "psycopg package is not installed"
                    _note_not_run(target, reason)
                    return "not run", [], "not run", reason
                admin_dsn = os.environ.get("TRUEQUERY_BENCH_PG_DSN")
                try:
                    if not admin_dsn:
                        if not allow_docker:
                            reason = "--no-docker passed and TRUEQUERY_BENCH_PG_DSN is unset"
                            _note_not_run(target, reason)
                            return "not run", [], "not run", reason
                        if not _docker_available():
                            reason = "Docker is unavailable and TRUEQUERY_BENCH_PG_DSN is unset"
                            _note_not_run(target, reason)
                            return "not run", [], "not run", reason
                        try:
                            docker_container, admin_dsn = (
                                _start_docker_postgres()
                            )
                        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                            raise _TargetUnavailable(
                                f"Docker postgres startup failed: {exc}"
                            ) from exc
                except _TargetUnavailable as exc:
                    reason = str(exc)
                    _note_not_run(target, reason)
                    return "not run", [], "not run", reason
            elif target == "mysql":
                if importlib.util.find_spec("pymysql") is None:
                    reason = "pymysql package is not installed"
                    _note_not_run(target, reason)
                    return "not run", [], "not run", reason
                admin_dsn = os.environ.get("TRUEQUERY_BENCH_MYSQL_DSN")
                try:
                    if not admin_dsn:
                        if not allow_docker:
                            reason = "--no-docker passed and TRUEQUERY_BENCH_MYSQL_DSN is unset"
                            _note_not_run(target, reason)
                            return "not run", [], "not run", reason
                        if not _docker_available():
                            reason = "Docker is unavailable and TRUEQUERY_BENCH_MYSQL_DSN is unset"
                            _note_not_run(target, reason)
                            return "not run", [], "not run", reason
                        try:
                            docker_container, admin_dsn = _start_docker_mysql()
                        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                            raise _TargetUnavailable(
                                f"Docker mysql startup failed: {exc}"
                            ) from exc
                except _TargetUnavailable as exc:
                    reason = str(exc)
                    _note_not_run(target, reason)
                    return "not run", [], "not run", reason
            elif target not in ("sqlite", "duckdb"):
                raise ValueError(f"unsupported DB target: {target}")

            results: list[dict] = []
            for s_idx, (schema_rel, group_cases) in enumerate(schema_groups):
                schema_sql = (BENCH_DIR / schema_rel).read_text(encoding="utf-8")
                extra_env: dict[str, str] = {}
                if target == "sqlite":
                    db_rel = f"data/bench_{s_idx}.sqlite"
                    db_path = proj / db_rel
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    con = sqlite3.connect(str(db_path))
                    try:
                        con.executescript(schema_sql)
                        con.commit()
                    finally:
                        con.close()
                    server_version = sqlite3.sqlite_version
                    _write_data_md(proj, "sqlite", path=db_rel)
                elif target == "duckdb":
                    import duckdb

                    db_rel = f"data/bench_{s_idx}.duckdb"
                    db_path = proj / db_rel
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    con = duckdb.connect(str(db_path))
                    try:
                        con.execute(schema_sql)
                    finally:
                        con.close()
                    server_version = _pkg_version("duckdb")
                    _write_data_md(proj, "duckdb", path=db_rel)
                elif target == "postgres":
                    try:
                        assert admin_dsn is not None
                        pg_fixture = _PostgresFixture(admin_dsn, schema_sql)
                    except _TargetUnavailable as exc:
                        reason = str(exc)
                        _note_not_run(target, reason)
                        return "not run", [], "not run", reason
                    pg_fixtures.append(pg_fixture)
                    server_version = pg_fixture.server_version
                    extra_env["TQ_BENCH_PG_DSN"] = pg_fixture.ro_dsn
                    _write_data_md(proj, "postgres", dsn_env="TQ_BENCH_PG_DSN")
                elif target == "mysql":
                    try:
                        assert admin_dsn is not None
                        my_fixture = _MysqlFixture(admin_dsn, schema_sql)
                    except _TargetUnavailable as exc:
                        reason = str(exc)
                        _note_not_run(target, reason)
                        return "not run", [], "not run", reason
                    my_fixtures.append(my_fixture)
                    server_version = my_fixture.server_version
                    extra_env["TQ_BENCH_MYSQL_DSN"] = my_fixture.ro_dsn
                    _write_data_md(proj, "mysql", dsn_env="TQ_BENCH_MYSQL_DSN")

                env = _isolated_env(xdg_root, extra_env)
                for case in group_cases:
                    # Fresh query file & fresh .truequery state per case so retry
                    # counters, session state, or filenames never leak across cases.
                    state_dir = proj / ".truequery"
                    if state_dir.exists():
                        shutil.rmtree(state_dir)
                    qpath = proj / "query.sql"
                    qpath.write_text(
                        (BENCH_DIR / case["sql_file"]).read_text(encoding="utf-8"),
                        encoding="utf-8",
                        newline="\n",
                    )
                    # Collect static receipt Not checked notices (e.g. recall_limits).
                    rev_code, review_payload, rev_stderr = _run_truequery(
                        cmd,
                        ["review", qpath.name, "--dialect", target, "--json"],
                        proj,
                        env,
                    )
                    argv = ["verify", "--query", qpath.name, "--json"]
                    if case.get("grain"):
                        argv.extend(["--grain", str(case["grain"])])
                    code, payload, stderr = _run_truequery(cmd, argv, proj, env)
                    expected_rules = list(case.get("expected_rules") or [])
                    rules = _extract_rules(target, payload)
                    advisory_rules = _extract_advisories(
                        target, payload, review_payload=review_payload
                    )
                    not_checked = _extract_not_checked(
                        target,
                        payload,
                        expected_rules,
                        review_payload=review_payload,
                    )
                    if rev_code not in (0, 1):
                        outcome = "ERROR"
                        err_msg = f"review exited {rev_code}: {rev_stderr}".strip()
                        if code not in (0, 1) and stderr:
                            err_msg = f"{err_msg}; verify exited {code}: {stderr}"
                        stderr = err_msg
                        if code in (0, 1):
                            code = rev_code
                    else:
                        outcome = _score_case(
                            case["label"], code, rules, expected_rules
                        )
                    advisory_only = bool(
                        advisory_rules and not rules and code == 0
                    )
                    results.append(
                        {
                            "id": case["id"],
                            "target": target,
                            "mistake_class": case["mistake_class"],
                            "label": case["label"],
                            "tricky_control": bool(case.get("tricky_control")),
                            "in_truequery_scope": bool(
                                case.get("in_truequery_scope")
                            ),
                            "added_after_first_run": bool(
                                case.get("added_after_first_run")
                            ),
                            "case_set": _case_set(case),
                            "expected_rules": expected_rules,
                            "exit_code": code,
                            "outcome": outcome,
                            "clean_flag_note": _clean_flag_note(case, outcome),
                            "rules": rules,
                            "advisory_rules": advisory_rules,
                            "advisory_only": advisory_only,
                            "not_checked": not_checked,
                            "stderr": stderr if outcome == "ERROR" else "",
                        }
                    )
                    qpath.unlink(missing_ok=True)
            return "run", results, server_version, ""
        finally:
            for pg_fixture in pg_fixtures:
                try:
                    pg_fixture.close()
                except Exception:
                    pass
            for my_fixture in my_fixtures:
                try:
                    my_fixture.close()
                except Exception:
                    pass
            _stop_docker(docker_container)


def _run_dbt_cases(
    cases: list[dict], cmd: list[str], xdg_root: Path
) -> tuple[str, list[dict], str]:
    if not cases:
        return "not run", [], "no cases selected"
    with tempfile.TemporaryDirectory(prefix="tq-bench-dbt-") as tmp:
        proj = Path(tmp).resolve() / "dbt_project"
        shutil.copytree(BENCH_DIR / "dbt_project", proj)
        env = _isolated_env(xdg_root)
        results: list[dict] = []
        for case in cases:
            rel_in_dbt = Path(case["sql_file"]).relative_to("dbt_project").as_posix()
            argv = ["review", rel_in_dbt, "--fail-on", "warning", "--json"]
            code, payload, stderr = _run_truequery(cmd, argv, proj, env)
            expected_rules = list(case.get("expected_rules") or [])
            rules = _extract_rules("dbt", payload)
            advisory_rules = _extract_advisories("dbt", payload)
            not_checked = _extract_not_checked("dbt", payload, expected_rules)
            outcome = _score_case(case["label"], code, rules, expected_rules)
            advisory_only = bool(advisory_rules and not rules and code == 0)
            results.append(
                {
                    "id": case["id"],
                    "target": "dbt",
                    "mistake_class": case["mistake_class"],
                    "label": case["label"],
                    "tricky_control": bool(case.get("tricky_control")),
                    "in_truequery_scope": bool(case.get("in_truequery_scope")),
                    "added_after_first_run": bool(
                        case.get("added_after_first_run")
                    ),
                    "case_set": _case_set(case),
                    "expected_rules": expected_rules,
                    "exit_code": code,
                    "outcome": outcome,
                    "clean_flag_note": _clean_flag_note(case, outcome),
                    "rules": rules,
                    "advisory_rules": advisory_rules,
                    "advisory_only": advisory_only,
                    "not_checked": not_checked,
                    "stderr": stderr if outcome == "ERROR" else "",
                }
            )
        return "run", results, ""


def _set_counts(cases: list[dict]) -> dict:
    return {
        "planted": sum(1 for c in cases if c["label"] == "planted"),
        "clean": sum(1 for c in cases if c["label"] == "clean"),
        "by_target": {
            t: {
                "planted": sum(
                    1 for c in cases if c["target"] == t and c["label"] == "planted"
                ),
                "clean": sum(
                    1 for c in cases if c["target"] == t and c["label"] == "clean"
                ),
            }
            for t in TARGETS
        },
    }


def run_benchmark(
    *,
    targets: tuple[str, ...] = TARGETS,
    case_ids: set[str] | None = None,
    allow_docker: bool = True,
) -> dict:
    all_cases = load_cases()
    path_problems = validate_case_paths(all_cases)
    if path_problems:
        raise ValueError("; ".join(path_problems))
    if case_ids is not None:
        selected = [c for c in all_cases if c["id"] in case_ids]
        missing = sorted(case_ids - {c["id"] for c in selected})
        if missing:
            raise ValueError(f"unknown case id(s): {', '.join(missing)}")
    else:
        selected = all_cases

    cmd = _truequery_cmd()
    target_status: dict[str, str] = {}
    target_reasons: dict[str, str] = {}
    server_versions: dict[str, str] = {}
    all_results: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="tq-bench-xdg-") as xdg_tmp:
        xdg_root = Path(xdg_tmp).resolve()
        for target in TARGETS:
            t_cases = [c for c in selected if c["target"] == target]
            if target not in targets:
                target_status[target] = "not run"
                target_reasons[target] = "excluded by --targets"
                continue
            if not t_cases:
                target_status[target] = "not run"
                target_reasons[target] = "no cases selected"
                continue
            if target == "dbt":
                status, res, reason = _run_dbt_cases(t_cases, cmd, xdg_root)
            else:
                status, res, srv_ver, reason = _run_db_cases(
                    target, t_cases, cmd, xdg_root, allow_docker=allow_docker
                )
                server_versions[target] = srv_ver
            target_status[target] = status
            if status == "run":
                all_results.extend(res)
            else:
                target_reasons[target] = reason
                all_results.extend(_not_run_row(c) for c in t_cases)

    blind_selected = [c for c in selected if _case_set(c) == "blind_2027_01_01"]
    set_b_selected = [c for c in selected if _case_set(c) == "set_b"]
    main_selected = [c for c in selected if _case_set(c) == "main"]
    sorted_results = sorted(all_results, key=lambda r: r["id"])
    return {
        "versions": _collect_versions(server_versions),
        "blind_2027_01_01_counts": _set_counts(blind_selected),
        "set_b_counts": _set_counts(set_b_selected),
        "total_frozen_planted": sum(
            1 for c in main_selected if c["label"] == "planted"
        ),
        "total_frozen_clean": sum(
            1 for c in main_selected if c["label"] == "clean"
        ),
        "target_counts": _set_counts(main_selected)["by_target"],
        "selected_target_counts": _set_counts(selected)["by_target"],
        "target_status": target_status,
        "target_reasons": target_reasons,
        "results_by_set": {
            "blind_2027_01_01": [
                r for r in sorted_results if r["case_set"] == "blind_2027_01_01"
            ],
            "set_b": [r for r in sorted_results if r["case_set"] == "set_b"],
            "main": [r for r in sorted_results if r["case_set"] == "main"],
        },
        "results": sorted_results,
    }


def _tally(rows: list[dict]) -> dict[str, int]:
    executed = [r for r in rows if r["outcome"] != "NOT_RUN"]
    planted = [r for r in executed if r["label"] == "planted"]
    clean = [r for r in executed if r["label"] == "clean"]
    return {
        "planted": len(planted),
        "in_scope_pairs": sum(1 for r in planted if r.get("in_truequery_scope")),
        "caught": sum(1 for r in planted if r["outcome"] == "CAUGHT"),
        "other": sum(1 for r in planted if r["outcome"] == "OTHER_FINDING"),
        "missed": sum(1 for r in planted if r["outcome"] == "MISSED"),
        "clean": len(clean),
        "quiet": sum(1 for r in clean if r["outcome"] == "QUIET"),
        "false_alarm": sum(1 for r in clean if r["outcome"] == "FALSE_ALARM"),
        "advisory_notes": sum(1 for r in executed if r.get("advisory_only")),
        "not_checked": sum(1 for r in executed if r.get("not_checked")),
        "errors": sum(1 for r in executed if r["outcome"] == "ERROR"),
    }


def _fmt_counts(t: dict[str, int]) -> str:
    return (
        f"{t['planted']:>7}  {t['caught']:>6}  {t['other']:>5}  {t['missed']:>6}  "
        f"{t['clean']:>5}  {t['quiet']:>5}  {t['false_alarm']:>10}  "
        f"{t['advisory_notes']:>8}  {t['not_checked']:>10}  {t['errors']:>6}"
    )


def _fmt_blind_counts(t: dict[str, int]) -> str:
    return (
        f"{t['planted']:>7}  {t['in_scope_pairs']:>7}  "
        f"{t['caught']:>6}  {t['other']:>5}  {t['missed']:>6}  "
        f"{t['clean']:>5}  {t['quiet']:>5}  {t['false_alarm']:>10}  "
        f"{t['advisory_notes']:>8}  {t['not_checked']:>10}  {t['errors']:>6}"
    )


def _render_extra_set(
    lines: list[str],
    *,
    title: str,
    short_title: str,
    scope_note: str,
    set_counts: dict,
    set_results: list[dict],
    status_map: dict[str, str],
    header_cols: str,
    sep_cols: str,
    show_in_scope_col: bool = False,
) -> None:
    p_cnt = set_counts.get("planted", 0)
    c_cnt = set_counts.get("clean", 0)
    if not (p_cnt or c_cnt):
        return
    by_target = set_counts.get("by_target") or {}
    executed = [r for r in set_results if r["outcome"] != "NOT_RUN"]
    tot = _tally(executed)
    s_targets = [
        t
        for t in TARGETS
        if (by_target.get(t) or {}).get("planted", 0)
        + (by_target.get(t) or {}).get("clean", 0)
        > 0
    ]
    if show_in_scope_col:
        target_hdr = (
            "Planted  InScope  Caught  Other  Missed  Clean  Quiet  "
            "FalseAlarm  AdvNotes  NotChecked  Errors"
        )
        target_sep = (
            "-------  -------  ------  -----  ------  -----  -----  "
            "----------  --------  ----------  ------"
        )
    else:
        target_hdr = header_cols
        target_sep = sep_cols
    lines.extend(
        [
            "",
            title,
            f"Target    {target_hdr}  Status",
            f"--------  {target_sep}  -------",
        ]
    )
    run_n = 0
    for target in s_targets:
        st = status_map[target]
        cp = by_target[target]["planted"]
        cc = by_target[target]["clean"]
        if st == "run":
            run_n += 1
            t_tally = _tally([r for r in executed if r["target"] == target])
            row_str = (
                _fmt_blind_counts(t_tally)
                if show_in_scope_col
                else _fmt_counts(t_tally)
            )
            lines.append(f"{target:<8}  {row_str}  {st}")
        else:
            in_col = f"  {'-':>7}" if show_in_scope_col else ""
            lines.append(
                f"{target:<8}  {cp:>7}{in_col}  {'-':>6}  {'-':>5}  {'-':>6}  "
                f"{cc:>5}  {'-':>5}  {'-':>10}  {'-':>8}  {'-':>10}  {'-':>6}  not run"
            )
    tot_row = _fmt_blind_counts(tot) if show_in_scope_col else _fmt_counts(tot)
    lines.extend(
        [
            f"--------  {target_sep}  -------",
            f"{'TOTAL':<8}  {tot_row}  {run_n}/{len(s_targets)} run",
            "",
            f"{short_title} by scope (targets run)",
            f"Scope                  {header_cols}",
            f"---------------------  {sep_cols}",
        ]
    )
    s_in = _tally([r for r in executed if r["in_truequery_scope"]])
    s_out = _tally([r for r in executed if not r["in_truequery_scope"]])
    lines.extend(
        [
            f"{'in_scope (default-on)':<21}  {_fmt_counts(s_in)}",
            f"{'out_of_scope':<21}  {_fmt_counts(s_out)}",
            f"---------------------  {sep_cols}",
            f"{'TOTAL':<21}  {_fmt_counts(tot)}",
            f"Note: {scope_note}",
            "",
            f"{short_title} by mistake class (targets run)",
            f"Mistake class                         {header_cols}",
            f"------------------------------------  {sep_cols}",
        ]
    )
    s_classes = sorted({r["mistake_class"] for r in executed})
    for mclass in s_classes:
        ct = _tally([r for r in executed if r["mistake_class"] == mclass])
        lines.append(f"{mclass:<36}  {_fmt_counts(ct)}")
    lines.extend(
        [
            f"------------------------------------  {sep_cols}",
            f"{'TOTAL':<36}  {_fmt_counts(tot)}",
        ]
    )
    s_flagged = [
        r for r in executed if r["label"] == "clean" and r["outcome"] == "FALSE_ALARM"
    ]
    if s_flagged:
        lines.extend(["", f"{short_title} flagged clean cases (counted in FalseAlarm)"])
        for r in s_flagged:
            note = r.get("clean_flag_note") or "false alarm"
            rule_str = ",".join(r["rules"]) if r["rules"] else "-"
            lines.append(f"  {r['id']}: {note} (rules={rule_str})")


def render_table(report: dict, *, details: bool = False) -> str:
    """Render deterministic plain-ASCII benchmark tables.

    Order (per owner reporting decisions):
    1. Blind set (40 cases, 2027-01-01) — first and apart
    2. Main set (written by the TrueQuery team) — totals exclude Blind set and Set B
    3. Set B (16 cases by a second writer, not blind: see the addendum) — excluded from public numbers
    """
    results = report["results"]
    by_set = report.get("results_by_set") or {
        "blind_2027_01_01": [
            r for r in results if r.get("case_set") == "blind_2027_01_01"
        ],
        "set_b": [r for r in results if r.get("case_set") == "set_b"],
        "main": [
            r
            for r in results
            if r.get("case_set", "main") == "main"
        ],
    }
    blind_results = by_set.get("blind_2027_01_01") or []
    set_b_results = by_set.get("set_b") or []
    main_results = by_set.get("main") or []
    executed = [r for r in main_results if r["outcome"] != "NOT_RUN"]

    status_map = report["target_status"]
    counts_map = report["target_counts"]
    blind_counts = report.get("blind_2027_01_01_counts") or {}
    set_b_counts = report.get("set_b_counts") or {}
    vers = report.get("versions") or {}

    header_cols = (
        "Planted  Caught  Other  Missed  Clean  Quiet  FalseAlarm  AdvNotes  NotChecked  Errors"
    )
    sep_cols = (
        "-------  ------  -----  ------  -----  -----  ----------  --------  ----------  ------"
    )

    hdr_parts: list[str] = []
    if blind_counts.get("planted") or blind_counts.get("clean"):
        hdr_parts.append(
            f"Blind set (40 cases, 2027-01-01): "
            f"{blind_counts.get('planted', 0)} planted, "
            f"{blind_counts.get('clean', 0)} clean"
        )
    if report.get("total_frozen_planted") or report.get("total_frozen_clean"):
        hdr_parts.append(
            f"Main set (written by the TrueQuery team): {report['total_frozen_planted']} planted, "
            f"{report['total_frozen_clean']} clean"
        )
    if set_b_counts.get("planted") or set_b_counts.get("clean"):
        hdr_parts.append(
            f"Set B (16 cases by a second writer, not blind: see the addendum; excluded from public numbers): "
            f"{set_b_counts.get('planted', 0)} planted, "
            f"{set_b_counts.get('clean', 0)} clean"
        )

    lines: list[str] = [
        f"TrueQuery Catch Benchmark ({'; '.join(hdr_parts)})",
        (
            f"Versions: truequery={vers.get('truequery', 'unknown')} "
            f"({vers.get('commit', 'unknown')}), "
            f"python={vers.get('python', 'unknown')}, "
            f"sqlite={vers.get('sqlite', 'unknown')}, "
            f"sqlglot={vers.get('sqlglot', 'unknown')}, "
            f"duckdb={vers.get('duckdb', 'unknown')}, "
            f"postgres={vers.get('postgres', 'not run')}, "
            f"mysql={vers.get('mysql', 'not run')}"
        ),
    ]

    # 1. Blind set (40 cases, 2027-01-01) — FIRST and apart.
    _render_extra_set(
        lines,
        title="Blind set (40 cases, 2027-01-01) — reported first and apart",
        short_title="Blind set (40 cases, 2027-01-01)",
        scope_note="scope labels frozen before any run (see blind/README.md).",
        set_counts=blind_counts,
        set_results=blind_results,
        status_map=status_map,
        header_cols=header_cols,
        sep_cols=sep_cols,
        show_in_scope_col=True,
    )

    # 2. Main set (written by the TrueQuery team) — SECOND; totals exclude Blind set and Set B.
    if report.get("total_frozen_planted") or report.get("total_frozen_clean"):
        lines.extend(
            [
                "",
                "Main set (written by the TrueQuery team) — By target",
                f"Target    {header_cols}  Status",
                f"--------  {sep_cols}  -------",
            ]
        )

        run_targets = 0
        for target in TARGETS:
            st = status_map[target]
            c_planted = counts_map[target]["planted"]
            c_clean = counts_map[target]["clean"]
            if st == "run":
                run_targets += 1
                t = _tally([r for r in executed if r["target"] == target])
                lines.append(f"{target:<8}  {_fmt_counts(t)}  {st}")
            else:
                lines.append(
                    f"{target:<8}  {c_planted:>7}  {'-':>6}  {'-':>5}  {'-':>6}  "
                    f"{c_clean:>5}  {'-':>5}  {'-':>10}  {'-':>8}  {'-':>10}  {'-':>6}  not run"
                )

        tot = _tally(executed)
        lines.extend(
            [
                f"--------  {sep_cols}  -------",
                f"{'TOTAL':<8}  {_fmt_counts(tot)}  {run_targets}/{len(TARGETS)} run",
            ]
        )

        reasons_map = report.get("target_reasons") or {}
        not_run_notes = [
            f"  {t}: {reasons_map[t]}"
            for t in TARGETS
            if status_map.get(t) != "run" and reasons_map.get(t)
        ]
        if not_run_notes:
            lines.append("Not run reasons:")
            lines.extend(not_run_notes)

        lines.extend(
            [
                "",
                "Main set (written by the TrueQuery team) — By scope (targets run)",
                f"Scope                  {header_cols}",
                f"---------------------  {sep_cols}",
            ]
        )

        in_scope_t = _tally([r for r in executed if r["in_truequery_scope"]])
        out_scope_t = _tally([r for r in executed if not r["in_truequery_scope"]])
        orig_t = _tally(
            [r for r in executed if not r.get("added_after_first_run")]
        )
        post_t = _tally([r for r in executed if r.get("added_after_first_run")])
        lines.extend(
            [
                f"{'in_scope (default-on)':<21}  {_fmt_counts(in_scope_t)}",
                f"{'out_of_scope':<21}  {_fmt_counts(out_scope_t)}",
                f"---------------------  {sep_cols}",
                f"{'TOTAL':<21}  {_fmt_counts(tot)}",
                "",
                "Main set (written by the TrueQuery team) — By set (targets run)",
                f"Set                    {header_cols}",
                f"---------------------  {sep_cols}",
                f"{'original_frozen':<21}  {_fmt_counts(orig_t)}",
                f"{'added_after_first_run':<21}  {_fmt_counts(post_t)}",
                f"---------------------  {sep_cols}",
                f"{'TOTAL':<21}  {_fmt_counts(tot)}",
                "",
                "Main set (written by the TrueQuery team) — By mistake class (targets run)",
                f"Mistake class                  {header_cols}",
                f"-----------------------------  {sep_cols}",
            ]
        )

        for mclass in MISTAKE_CLASSES:
            rows = [r for r in executed if r["mistake_class"] == mclass]
            if not rows:
                continue
            t = _tally(rows)
            lines.append(f"{mclass:<29}  {_fmt_counts(t)}")

        lines.extend(
            [
                f"-----------------------------  {sep_cols}",
                f"{'TOTAL':<29}  {_fmt_counts(tot)}",
            ]
        )

        flagged_clean = [
            r for r in executed if r["label"] == "clean" and r["outcome"] == "FALSE_ALARM"
        ]
        if flagged_clean:
            lines.extend(["", "Flagged clean cases (counted in FalseAlarm)"])
            for r in flagged_clean:
                note = r.get("clean_flag_note") or "false alarm"
                rule_str = ",".join(r["rules"]) if r["rules"] else "-"
                lines.append(f"  {r['id']}: {note} (rules={rule_str})")

    # 3. Set B (not blind, excluded from public numbers) — THIRD and apart.
    if set_b_counts.get("planted") or set_b_counts.get("clean"):
        lines.extend(
            [
                "",
                "Methodology note: an earlier 16-case set (Set B) was set aside because its writer had seen TrueQuery's documentation; see benchmarks/catch/blind/README.md. Set B is excluded from public numbers and shown below for completeness only.",
            ]
        )
    _render_extra_set(
        lines,
        title="Set B (16 cases by a second writer, not blind: see the addendum)",
        short_title="Set B",
        scope_note="scope labels set by the builder after the cases were written; not frozen before the first run.",
        set_counts=set_b_counts,
        set_results=set_b_results,
        status_map=status_map,
        header_cols=header_cols,
        sep_cols=sep_cols,
    )

    def _detail_line(r: dict) -> str:
        outcome = r["outcome"]
        outcome_label = "not run" if outcome == "NOT_RUN" else outcome
        exit_str = "-" if r["exit_code"] is None else str(r["exit_code"])
        rule_str = ",".join(r["rules"]) if r["rules"] else "-"
        adv_str = ",".join(r["advisory_rules"]) if r.get("advisory_rules") else "-"
        nc_str = "; ".join(r["not_checked"]) if r.get("not_checked") else "-"
        note_suffix = (
            f"  note={r['clean_flag_note']}" if r.get("clean_flag_note") else ""
        )
        return (
            f"  {r['id']:<28}  {r['label']:<7}  {outcome_label:<13}  "
            f"exit={exit_str}  rules={rule_str}  advisories={adv_str}  "
            f"not_checked={nc_str}{note_suffix}"
        )

    if details:
        if blind_results:
            lines.extend(["", "Per-case details — Blind set (40 cases, 2027-01-01)"])
            for r in blind_results:
                lines.append(_detail_line(r))
        if main_results:
            lines.extend(["", "Per-case details — Main set (written by the TrueQuery team)"])
            for r in main_results:
                lines.append(_detail_line(r))
        if set_b_results:
            lines.extend(
                [
                    "",
                    "Per-case details — Set B (16 cases by a second writer, not blind: see the addendum)",
                ]
            )
            for r in set_b_results:
                lines.append(_detail_line(r))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Run the TrueQuery public catch benchmark (deterministic, no LLM)."
    )
    ap.add_argument(
        "--verify-hashes",
        action="store_true",
        help="verify SHA256SUMS against frozen files and exit",
    )
    ap.add_argument(
        "--targets",
        default=None,
        help="comma-separated subset of targets (sqlite,duckdb,postgres,mysql,dbt)",
    )
    ap.add_argument(
        "--cases",
        default=None,
        help="comma-separated subset of case IDs",
    )
    ap.add_argument(
        "--no-docker",
        action="store_true",
        help="do not start Docker containers for postgres/mysql",
    )
    ap.add_argument(
        "--details",
        action="store_true",
        help="append per-case outcomes and fired rules below the summary tables",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON instead of the text table",
    )
    ap.add_argument(
        "--require-targets",
        action="store_true",
        help="exit 1 if any requested target with selected cases was not run",
    )
    args = ap.parse_args(argv)

    problems = verify_hashes()
    if problems:
        for msg in problems:
            print(f"catch-bench: {msg}", file=sys.stderr)
        return 2
    if args.verify_hashes:
        print("SHA256SUMS OK")
        return 0

    targets = TARGETS
    if args.targets:
        parsed = tuple(t.strip() for t in args.targets.split(",") if t.strip())
        unknown = [t for t in parsed if t not in TARGETS]
        if unknown:
            print(
                f"catch-bench: unknown target(s): {', '.join(unknown)}",
                file=sys.stderr,
            )
            return 2
        targets = parsed

    case_ids = None
    if args.cases:
        case_ids = {c.strip() for c in args.cases.split(",") if c.strip()}

    try:
        report = run_benchmark(
            targets=targets,
            case_ids=case_ids,
            allow_docker=not args.no_docker,
        )
    except ValueError as exc:
        print(f"catch-bench: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_table(report, details=args.details))
    if args.require_targets:
        sel_counts = report.get("selected_target_counts") or report["target_counts"]
        failed_targets = [
            t
            for t in targets
            if (sel_counts[t]["planted"] + sel_counts[t]["clean"]) > 0
            and report["target_status"].get(t) != "run"
        ]
        if failed_targets:
            print(
                f"catch-bench: required target(s) not run: {', '.join(failed_targets)}",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
