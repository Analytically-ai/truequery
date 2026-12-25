#!/usr/bin/env python3
"""Deterministic CLI runner for the TrueQuery public catch benchmark (W5-2).

Runs TrueQuery's CLI (no LLM anywhere) against the frozen planted and clean SQL
cases in `benchmarks/catch/` and prints a byte-for-byte reproducible table
reporting catches, misses, false alarms, and not-checked cases.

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
import importlib.util
import json
import os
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
CASES_FILE = BENCH_DIR / "cases.yaml"
SUMS_FILE = BENCH_DIR / "SHA256SUMS"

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
    "sql_logic_and_dbt_hygiene",
)


def load_cases(cases_file: Path = CASES_FILE) -> list[dict]:
    doc = yaml.safe_load(cases_file.read_text(encoding="utf-8"))
    return list(doc["cases"])


def verify_hashes(bench_dir: Path = BENCH_DIR) -> list[str]:
    """Verify every entry in SHA256SUMS matches the file on disk."""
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
    on_disk: set[str] = {"cases.yaml"}
    for sub in ("schemas", "dbt_project", "cases"):
        sub_dir = bench_dir / sub
        if sub_dir.is_dir():
            for path in sub_dir.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts:
                    on_disk.add(path.relative_to(bench_dir).as_posix())
    for extra in sorted(on_disk - recorded):
        problems.append(f"unhashed file in frozen area: {extra}")
    return problems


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


def _isolated_env(xdg_root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(xdg_root / "config")
    env["XDG_CACHE_HOME"] = str(xdg_root / "cache")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("MUSE_SESSION_ID", None)
    if extra:
        env.update(extra)
    return env


def _run_truequery(
    cmd: list[str],
    args: list[str],
    cwd: Path,
    env: dict[str, str],
) -> tuple[int, dict | None, str]:
    proc = subprocess.run(
        cmd + args,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    payload = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = None
    return proc.returncode, payload, proc.stderr.strip()


def _extract_rules(target: str, payload: dict | None) -> list[str]:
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
        if chk.get("status") == "fail" and chk.get("rule"):
            rules.append(str(chk["rule"]))
    return sorted(set(rules))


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

        with psycopg.connect(admin_dsn, autocommit=True) as con:
            con.execute(f'CREATE DATABASE "{self.db}"')

        db_admin = make_conninfo(admin_dsn, dbname=self.db)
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

        con = pymysql.connect(**self._conn_kw)
        try:
            with con.cursor() as cur:
                cur.execute(f"CREATE DATABASE `{self.db}`")
                cur.execute(f"USE `{self.db}`")
                for stmt in _split_sql(schema_sql):
                    cur.execute(stmt)
                cur.execute(
                    f"CREATE USER '{self.ro_user}'@'%' IDENTIFIED BY '{self.ro_pw}'"
                )
                cur.execute(
                    f"GRANT SELECT, SHOW VIEW ON `{self.db}`.* TO '{self.ro_user}'@'%'"
                )
        finally:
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
            "postgres:16",
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(60):
        probe = subprocess.run(
            ["docker", "exec", name, "pg_isready", "-U", "postgres", "-h", "127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if probe.returncode == 0:
            break
        time.sleep(1)
    return name, f"postgresql://postgres:{pw}@127.0.0.1:15432/postgres"


def _start_docker_mysql() -> tuple[str, str]:
    name = f"tq-bench-my-{secrets.token_hex(4)}"
    pw = "bench-only-pw"
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", "--name", name,
            "-e", f"MYSQL_ROOT_PASSWORD={pw}",
            "-p", "127.0.0.1:13307:3306",
            "mysql:8.4",
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(90):
        probe = subprocess.run(
            ["docker", "exec", name, "mysql", "-h", "127.0.0.1", "-uroot", f"-p{pw}", "-e", "SELECT 1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if probe.returncode == 0:
            break
        time.sleep(1)
    return name, f"mysql://root:{pw}@127.0.0.1:13307/mysql"


def _stop_docker(name: str | None) -> None:
    if name:
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


def _write_data_md(proj: Path, kind: str, *, path: str | None = None, dsn_env: str | None = None) -> None:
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


def _run_db_cases(
    target: str,
    cases: list[dict],
    cmd: list[str],
    xdg_root: Path,
    *,
    allow_docker: bool,
) -> tuple[str, list[dict]]:
    """Run all cases for one database target. Returns (status, case_results)."""
    if not cases:
        return "not run", []

    schema_rel = cases[0]["schema"]
    schema_sql = (BENCH_DIR / schema_rel).read_text(encoding="utf-8")

    if target == "duckdb" and importlib.util.find_spec("duckdb") is None:
        return "not run", []

    docker_container: str | None = None
    pg_fixture: _PostgresFixture | None = None
    my_fixture: _MysqlFixture | None = None
    extra_env: dict[str, str] = {}

    with tempfile.TemporaryDirectory(prefix=f"tq-bench-{target}-") as tmp:
        proj = Path(tmp).resolve() / "proj"
        proj.mkdir()
        try:
            if target == "sqlite":
                db_path = proj / "data" / "bench.sqlite"
                db_path.parent.mkdir(parents=True)
                con = sqlite3.connect(str(db_path))
                try:
                    con.executescript(schema_sql)
                    con.commit()
                finally:
                    con.close()
                _write_data_md(proj, "sqlite", path="data/bench.sqlite")
            elif target == "duckdb":
                import duckdb

                db_path = proj / "data" / "bench.duckdb"
                db_path.parent.mkdir(parents=True)
                con = duckdb.connect(str(db_path))
                try:
                    con.execute(schema_sql)
                finally:
                    con.close()
                _write_data_md(proj, "duckdb", path="data/bench.duckdb")
            elif target == "postgres":
                if importlib.util.find_spec("psycopg") is None:
                    return "not run", []
                admin_dsn = os.environ.get("TRUEQUERY_BENCH_PG_DSN")
                if not admin_dsn:
                    if allow_docker and _docker_available():
                        docker_container, admin_dsn = _start_docker_postgres()
                    else:
                        return "not run", []
                pg_fixture = _PostgresFixture(admin_dsn, schema_sql)
                extra_env["TQ_BENCH_PG_DSN"] = pg_fixture.ro_dsn
                _write_data_md(proj, "postgres", dsn_env="TQ_BENCH_PG_DSN")
            elif target == "mysql":
                if importlib.util.find_spec("pymysql") is None:
                    return "not run", []
                admin_dsn = os.environ.get("TRUEQUERY_BENCH_MYSQL_DSN")
                if not admin_dsn:
                    if allow_docker and _docker_available():
                        docker_container, admin_dsn = _start_docker_mysql()
                    else:
                        return "not run", []
                my_fixture = _MysqlFixture(admin_dsn, schema_sql)
                extra_env["TQ_BENCH_MYSQL_DSN"] = my_fixture.ro_dsn
                _write_data_md(proj, "mysql", dsn_env="TQ_BENCH_MYSQL_DSN")
            else:
                raise ValueError(f"unsupported DB target: {target}")

            env = _isolated_env(xdg_root, extra_env)
            results: list[dict] = []
            for case in cases:
                # Fresh query file & fresh .truequery state per case so retry
                # counters or session state never leak across cases.
                state_dir = proj / ".truequery"
                if state_dir.exists():
                    shutil.rmtree(state_dir)
                qpath = proj / f"{case['id']}.sql"
                qpath.write_text(
                    (BENCH_DIR / case["sql_file"]).read_text(encoding="utf-8"),
                    encoding="utf-8",
                    newline="\n",
                )
                argv = ["verify", "--query", qpath.name, "--json"]
                if case.get("grain"):
                    argv.extend(["--grain", str(case["grain"])])
                code, payload, stderr = _run_truequery(cmd, argv, proj, env)
                rules = _extract_rules(target, payload)
                if code == 1:
                    verdict = "flagged"
                elif code == 0:
                    verdict = "clean"
                else:
                    verdict = "not_checked"
                results.append(
                    {
                        "id": case["id"],
                        "target": target,
                        "mistake_class": case["mistake_class"],
                        "label": case["label"],
                        "tricky_control": bool(case.get("tricky_control")),
                        "in_truequery_scope": bool(case.get("in_truequery_scope")),
                        "exit_code": code,
                        "verdict": verdict,
                        "rules": rules,
                        "stderr": stderr if verdict == "not_checked" else "",
                    }
                )
                qpath.unlink(missing_ok=True)
            return "run", results
        finally:
            if pg_fixture is not None:
                pg_fixture.close()
            if my_fixture is not None:
                my_fixture.close()
            _stop_docker(docker_container)


def _run_dbt_cases(
    cases: list[dict], cmd: list[str], xdg_root: Path
) -> tuple[str, list[dict]]:
    if not cases:
        return "not run", []
    with tempfile.TemporaryDirectory(prefix="tq-bench-dbt-") as tmp:
        proj = Path(tmp).resolve() / "dbt_project"
        shutil.copytree(BENCH_DIR / "dbt_project", proj)
        env = _isolated_env(xdg_root)
        results: list[dict] = []
        for case in cases:
            rel_in_dbt = Path(case["sql_file"]).relative_to("dbt_project").as_posix()
            argv = ["detect", rel_in_dbt, "--fail-on", "warning", "--json"]
            code, payload, stderr = _run_truequery(cmd, argv, proj, env)
            rules = _extract_rules("dbt", payload)
            if code == 1:
                verdict = "flagged"
            elif code == 0:
                verdict = "clean"
            else:
                verdict = "not_checked"
            results.append(
                {
                    "id": case["id"],
                    "target": "dbt",
                    "mistake_class": case["mistake_class"],
                    "label": case["label"],
                    "tricky_control": bool(case.get("tricky_control")),
                    "in_truequery_scope": bool(case.get("in_truequery_scope")),
                    "exit_code": code,
                    "verdict": verdict,
                    "rules": rules,
                    "stderr": stderr if verdict == "not_checked" else "",
                }
            )
        return "run", results


def run_benchmark(
    *,
    targets: tuple[str, ...] = TARGETS,
    case_ids: set[str] | None = None,
    allow_docker: bool = True,
) -> dict:
    all_cases = load_cases()
    if case_ids is not None:
        selected = [c for c in all_cases if c["id"] in case_ids]
        missing = sorted(case_ids - {c["id"] for c in selected})
        if missing:
            raise ValueError(f"unknown case id(s): {', '.join(missing)}")
    else:
        selected = all_cases

    cmd = _truequery_cmd()
    target_status: dict[str, str] = {}
    all_results: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="tq-bench-xdg-") as xdg_tmp:
        xdg_root = Path(xdg_tmp).resolve()
        for target in TARGETS:
            t_cases = [c for c in selected if c["target"] == target]
            if target not in targets or not t_cases:
                target_status[target] = "not run"
                continue
            if target == "dbt":
                status, res = _run_dbt_cases(t_cases, cmd, xdg_root)
            else:
                status, res = _run_db_cases(
                    target, t_cases, cmd, xdg_root, allow_docker=allow_docker
                )
            target_status[target] = status
            all_results.extend(res)

    return {
        "total_frozen_planted": sum(1 for c in selected if c["label"] == "planted"),
        "total_frozen_clean": sum(1 for c in selected if c["label"] == "clean"),
        "target_counts": {
            t: {
                "planted": sum(
                    1 for c in selected if c["target"] == t and c["label"] == "planted"
                ),
                "clean": sum(
                    1 for c in selected if c["target"] == t and c["label"] == "clean"
                ),
            }
            for t in TARGETS
        },
        "target_status": target_status,
        "results": sorted(all_results, key=lambda r: r["id"]),
    }


def _tally(rows: list[dict]) -> dict[str, int]:
    planted = [r for r in rows if r["label"] == "planted"]
    clean = [r for r in rows if r["label"] == "clean"]
    return {
        "planted": len(planted),
        "caught": sum(1 for r in planted if r["verdict"] == "flagged"),
        "missed": sum(1 for r in planted if r["verdict"] == "clean"),
        "clean": len(clean),
        "false_alarm": sum(1 for r in clean if r["verdict"] == "flagged"),
        "not_checked": sum(1 for r in rows if r["verdict"] == "not_checked"),
    }


def render_table(report: dict, *, details: bool = False) -> str:
    """Render deterministic plain-ASCII benchmark tables."""
    results = report["results"]
    status_map = report["target_status"]
    counts_map = report["target_counts"]

    lines: list[str] = [
        f"TrueQuery Catch Benchmark "
        f"(cases: {report['total_frozen_planted']} planted, "
        f"{report['total_frozen_clean']} clean)",
        "",
        "By target",
        "Target    Planted  Caught  Missed  Clean  FalseAlarm  NotChecked  Status",
        "--------  -------  ------  ------  -----  ----------  ----------  -------",
    ]

    run_targets = 0
    for target in TARGETS:
        st = status_map[target]
        c_planted = counts_map[target]["planted"]
        c_clean = counts_map[target]["clean"]
        if st == "run":
            run_targets += 1
            t = _tally([r for r in results if r["target"] == target])
            lines.append(
                f"{target:<8}  {t['planted']:>7}  {t['caught']:>6}  {t['missed']:>6}  "
                f"{t['clean']:>5}  {t['false_alarm']:>10}  {t['not_checked']:>10}  {st}"
            )
        else:
            lines.append(
                f"{target:<8}  {c_planted:>7}  {'-':>6}  {'-':>6}  "
                f"{c_clean:>5}  {'-':>10}  {'-':>10}  not run"
            )

    tot = _tally(results)
    lines.extend(
        [
            "--------  -------  ------  ------  -----  ----------  ----------  -------",
            f"{'TOTAL':<8}  {tot['planted']:>7}  {tot['caught']:>6}  {tot['missed']:>6}  "
            f"{tot['clean']:>5}  {tot['false_alarm']:>10}  {tot['not_checked']:>10}  "
            f"{run_targets}/{len(TARGETS)} run",
            "",
            "By mistake class (targets run)",
            "Mistake class                  Planted  Caught  Missed  Clean  FalseAlarm  NotChecked",
            "-----------------------------  -------  ------  ------  -----  ----------  ----------",
        ]
    )

    for mclass in MISTAKE_CLASSES:
        rows = [r for r in results if r["mistake_class"] == mclass]
        if not rows:
            continue
        t = _tally(rows)
        lines.append(
            f"{mclass:<29}  {t['planted']:>7}  {t['caught']:>6}  {t['missed']:>6}  "
            f"{t['clean']:>5}  {t['false_alarm']:>10}  {t['not_checked']:>10}"
        )

    lines.extend(
        [
            "-----------------------------  -------  ------  ------  -----  ----------  ----------",
            f"{'TOTAL':<29}  {tot['planted']:>7}  {tot['caught']:>6}  {tot['missed']:>6}  "
            f"{tot['clean']:>5}  {tot['false_alarm']:>10}  {tot['not_checked']:>10}",
        ]
    )

    if details:
        lines.extend(["", "Per-case details"])
        for r in results:
            outcome = (
                "NOT_CHECKED"
                if r["verdict"] == "not_checked"
                else (
                    "CAUGHT"
                    if r["label"] == "planted" and r["verdict"] == "flagged"
                    else (
                        "MISSED"
                        if r["label"] == "planted"
                        else (
                            "FALSE_ALARM"
                            if r["verdict"] == "flagged"
                            else "CLEAN_OK"
                        )
                    )
                )
            )
            rule_str = ",".join(r["rules"]) if r["rules"] else "-"
            lines.append(
                f"  {r['id']:<28}  {r['label']:<7}  {outcome:<11}  "
                f"exit={r['exit_code']}  rules={rule_str}"
            )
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
