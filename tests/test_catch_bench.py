"""Tests for the W5-2 catch benchmark runner (fast unmodified subset + unit tests)."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BENCH = REPO / "benchmarks" / "catch"
RUNNER_PATH = BENCH / "run.py"


def _runner():
    spec = importlib.util.spec_from_file_location("catch_bench_runner", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frozen_hashes_and_case_counts():
    mod = _runner()
    assert mod.verify_hashes() == []
    cases = mod.load_cases()
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    main_cases = [c for c in cases if mod._case_set(c) == "main"]
    set_b_cases = [c for c in cases if mod._case_set(c) == "set_b"]
    blind_cases = [c for c in cases if mod._case_set(c) == "blind_2027_01_01"]
    assert sum(1 for c in main_cases if c["label"] == "planted") == 50
    assert sum(1 for c in main_cases if c["label"] == "clean") == 50
    assert sum(1 for c in set_b_cases if c["label"] == "planted") == 8
    assert sum(1 for c in set_b_cases if c["label"] == "clean") == 8
    assert sum(1 for c in blind_cases if c["label"] == "planted") == 20
    assert sum(1 for c in blind_cases if c["label"] == "clean") == 20
    assert all(c.get("added_after_first_run") for c in set_b_cases + blind_cases)
    assert all(isinstance(c.get("in_truequery_scope"), bool) for c in set_b_cases + blind_cases)
    assert set(c["target"] for c in main_cases) == set(mod.TARGETS)
    # Every planted case explicitly declares expected_rules (possibly empty).
    for c in cases:
        if c["label"] == "planted":
            assert isinstance(c.get("expected_rules"), list)
    # Post-run replacement / rewritten pairs are explicitly tagged.
    added = {c["id"] for c in cases if c.get("added_after_first_run")}
    assert {
        "dbt_logic_01_planted",
        "dbt_logic_01_clean",
        "dbt_logic_02_planted",
        "dbt_logic_02_clean",
        "duckdb_math_01_planted",
        "duckdb_math_01_clean",
        "dbt_null_01_planted",
        "dbt_null_01_clean",
        "postgres_ljoin_01_planted",
        "postgres_ljoin_01_clean",
    }.issubset(added)


def test_runner_deterministic_on_three_cases(capsys):
    mod = _runner()
    # Three unmodified SQLite cases so unit tests stay fast and touch no
    # post-run-edited SQL queries.
    subset = [
        "--no-docker",
        "--details",
        "--cases",
        "sqlite_fanout_01_planted,sqlite_fanout_01_clean,sqlite_grain_01_planted",
    ]
    assert mod.main(subset) == 0
    first, err1 = capsys.readouterr()
    assert err1 == ""

    assert mod.main(subset) == 0
    second, err2 = capsys.readouterr()
    assert err2 == ""

    assert first == second
    assert "TrueQuery Catch Benchmark" in first
    assert "Versions: truequery=" in first
    assert f"sqlite={sqlite3.sqlite_version}" in first
    assert "Main set (written by the TrueQuery team) — By scope (targets run)" in first
    assert "in_scope (default-on)" in first
    assert "out_of_scope" in first
    assert "Main set (written by the TrueQuery team) — By set (targets run)" in first
    assert "original_frozen" in first
    assert "added_after_first_run" in first
    assert "AdvNotes" in first
    assert "Other" in first and "Quiet" in first and "Errors" in first
    assert "CLEAN_OK" not in first
    assert "QUIET" in first
    assert "CAUGHT" in first
    assert "postgres" in first and "not run" in first
    assert "mysql" in first and "not run" in first


def test_runner_verify_hashes_flag(capsys):
    mod = _runner()
    assert mod.main(["--verify-hashes"]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert out.strip() == "SHA256SUMS OK"


def test_scoring_and_real_cli_not_checked_extraction(tmp_path):
    mod = _runner()
    # Planted: matching expected rule -> CAUGHT
    assert (
        mod._score_case(
            "planted", 1, ["result/join-fanout", "sql/other"], ["result/join-fanout"]
        )
        == "CAUGHT"
    )
    # Planted: exit 1 with only unrelated rule -> OTHER_FINDING (not CAUGHT)
    assert (
        mod._score_case(
            "planted",
            1,
            ["result/empty-result"],
            ["sql/integer-division-truncation"],
        )
        == "OTHER_FINDING"
    )
    # Planted out-of-scope (empty expected_rules) flagged -> OTHER_FINDING
    assert mod._score_case("planted", 1, ["sql/something"], []) == "OTHER_FINDING"
    # Planted: exit 0 -> MISSED
    assert mod._score_case("planted", 0, [], ["result/join-fanout"]) == "MISSED"
    # Clean: exit 0 -> QUIET; exit 1 -> FALSE_ALARM
    assert mod._score_case("clean", 0, [], []) == "QUIET"
    assert mod._score_case("clean", 1, ["result/join-fanout"], []) == "FALSE_ALARM"
    # Non-0/1 exit -> ERROR (distinct from NotChecked)
    assert mod._score_case("planted", 2, [], ["result/join-fanout"]) == "ERROR"
    assert mod._score_case("clean", 2, [], []) == "ERROR"

    # Real CLI output from `truequery review --json` and `verify --query --json`
    # on a throwaway SQLite project with column integer division (no hand-made dict).
    proj = tmp_path / "proj"
    proj.mkdir()
    db_path = proj / "d.sqlite"
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("CREATE TABLE t (id INTEGER, s TEXT)")
        con.execute("INSERT INTO t VALUES (1, 'ok'), (2, 'no')")
        con.commit()
    finally:
        con.close()
    mod._write_data_md(proj, "sqlite", path="d.sqlite")
    (proj / "div.sql").write_text(
        "SELECT SUM(CASE WHEN s = 'ok' THEN 1 ELSE 0 END) / COUNT(*) AS r FROM t;\n",
        encoding="utf-8",
        newline="\n",
    )
    (proj / "plain.sql").write_text(
        "SELECT id, s FROM t WHERE s = 'ok';\n",
        encoding="utf-8",
        newline="\n",
    )

    cmd = mod._truequery_cmd()
    env = mod._isolated_env(tmp_path / "xdg")

    # 1. Real `review --json` (as used by dbt and DB static recall-limit pass)
    rc_rev, rev_payload, _ = mod._run_truequery(
        cmd, ["review", "div.sql", "--fail-on", "warning", "--json"], proj, env
    )
    assert rc_rev == 0
    assert isinstance(rev_payload, dict)
    dbt_style_nc = mod._extract_not_checked("dbt", rev_payload, [])
    assert any("integer division" in msg for msg in dbt_style_nc)

    # 2. Real `verify --query --json` paired with real `review --json` on DB target
    rc_ver, ver_payload, _ = mod._run_truequery(
        cmd, ["verify", "--query", "div.sql", "--json"], proj, env
    )
    assert rc_ver == 0
    assert isinstance(ver_payload, dict)
    db_nc = mod._extract_not_checked(
        "sqlite",
        ver_payload,
        ["sql/integer-division-truncation"],
        review_payload=rev_payload,
    )
    assert any("integer division" in msg for msg in db_nc)

    # 3. Clean query with no recall limits and no not_verified checks -> empty NotChecked
    _, plain_rev, _ = mod._run_truequery(
        cmd, ["review", "plain.sql", "--dialect", "sqlite", "--json"], proj, env
    )
    _, plain_ver, _ = mod._run_truequery(
        cmd, ["verify", "--query", "plain.sql", "--json"], proj, env
    )
    assert (
        mod._extract_not_checked("sqlite", plain_ver, [], review_payload=plain_rev)
        == []
    )


def test_docker_failure_returns_not_run_with_reason_and_no_traceback(
    monkeypatch, capsys
):
    mod = _runner()
    monkeypatch.delenv("TRUEQUERY_BENCH_PG_DSN", raising=False)
    monkeypatch.setattr(mod, "_docker_available", lambda: True)
    real_find_spec = mod.importlib.util.find_spec
    monkeypatch.setattr(
        mod.importlib.util,
        "find_spec",
        lambda name: object() if name == "psycopg" else real_find_spec(name),
    )

    def _boom():
        raise subprocess.CalledProcessError(125, ["docker", "run"])

    monkeypatch.setattr(mod, "_start_docker_postgres", _boom)

    rc = mod.main(["--targets", "postgres", "--details"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "postgres not run:" in err
    assert "Traceback" not in out
    assert "Traceback" not in err
    assert "postgres" in out and "not run" in out
    assert "Not run reasons:" in out
    assert "Docker postgres startup failed" in out
    assert "postgres_fanout_01_planted" in out

    # --require-targets exits 1 when a requested target was not run.
    rc_req = mod.main(["--targets", "postgres", "--require-targets", "--json"])
    out_json, err_req = capsys.readouterr()
    assert rc_req == 1
    assert "required target(s) not run: postgres" in err_req
    import json

    parsed = json.loads(out_json)
    assert "Docker postgres startup failed" in parsed["target_reasons"]["postgres"]


def test_schema_error_raises_instead_of_not_run(monkeypatch):
    mod = _runner()
    monkeypatch.setenv("TRUEQUERY_BENCH_PG_DSN", "postgresql://fake/db")
    real_find_spec = mod.importlib.util.find_spec
    monkeypatch.setattr(
        mod.importlib.util,
        "find_spec",
        lambda name: object() if name == "psycopg" else real_find_spec(name),
    )

    class _BadSchemaFixture:
        def __init__(self, admin_dsn: str, schema_sql: str) -> None:
            raise ValueError("syntax error in schema.sql")

    monkeypatch.setattr(mod, "_PostgresFixture", _BadSchemaFixture)
    with pytest.raises(ValueError, match="syntax error in schema.sql"):
        mod.run_benchmark(targets=("postgres",), allow_docker=False)


def test_truequery_commit_reports_external_and_dirty(monkeypatch, tmp_path):
    mod = _runner()
    # 1. Site-packages install outside checkout -> external
    ext_pkg = tmp_path / "site-packages" / "truequery"
    ext_pkg.mkdir(parents=True)
    init_py = ext_pkg / "__init__.py"
    init_py.write_text("", encoding="utf-8")

    class _FakeSpec:
        def __init__(self, origin: str) -> None:
            self.origin = origin

    monkeypatch.setattr(
        mod.importlib.util, "find_spec", lambda name: _FakeSpec(str(init_py))
    )
    assert mod._truequery_commit() == "external"

    # 2. A .venv inside THIS checkout holding an older engine wheel -> STILL external!
    venv_pkg = (
        REPO / ".venv" / "lib" / "python3.12" / "site-packages" / "truequery" / "__init__.py"
    )
    monkeypatch.setattr(
        mod.importlib.util, "find_spec", lambda name: _FakeSpec(str(venv_pkg))
    )
    assert mod._truequery_commit() == "external"

    # 3. Editable checkout with tracked changes -> <sha>+dirty
    src_init = REPO / "plugin" / "engine" / "src" / "truequery" / "__init__.py"
    monkeypatch.setattr(
        mod.importlib.util, "find_spec", lambda name: _FakeSpec(str(src_init))
    )

    def _fake_git(cmd, **kw):
        if "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{REPO}\n", stderr="")
        if "rev-parse" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="abc1234\n", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" M plugin/engine/src/truequery/cli.py\n", stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(mod.subprocess, "run", _fake_git)
    assert mod._truequery_commit() == "abc1234+dirty"

    # 4. An engine copy with NO .git of its own nested inside another git repo
    #    must report "unknown commit", never the outer repo's commit!
    outer = tmp_path / "outer_repo"
    nested = outer / "copy" / "plugin" / "engine" / "src" / "truequery"
    nested.mkdir(parents=True)
    nested_init = nested / "__init__.py"
    nested_init.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        mod.importlib.util, "find_spec", lambda name: _FakeSpec(str(nested_init))
    )

    def _fake_outer_git(cmd, **kw):
        if "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{outer}\n", stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(mod.subprocess, "run", _fake_outer_git)
    assert mod._truequery_commit() == "unknown commit"


def test_case_paths_security_l4(tmp_path):
    """L4: absolute paths, .., symlinks out, and unlisted files fail validation (exit 2)."""
    mod = _runner()
    outside = tmp_path / "outside.sql"
    outside.write_text("SELECT 1;\n", encoding="utf-8")

    bench = tmp_path / "bench"
    (bench / "cases" / "sqlite").mkdir(parents=True)
    (bench / "schemas").mkdir(parents=True)
    good_sql = bench / "cases" / "sqlite" / "ok.sql"
    good_sql.write_text("SELECT 1;\n", encoding="utf-8")
    unlisted_sql = bench / "cases" / "sqlite" / "unlisted.sql"
    unlisted_sql.write_text("SELECT 1;\n", encoding="utf-8")
    good_schema = bench / "schemas" / "s.sql"
    good_schema.write_text("CREATE TABLE t(id INT);\n", encoding="utf-8")
    link_sql = bench / "cases" / "sqlite" / "link.sql"
    link_sql.symlink_to(outside)

    recorded = {"cases/sqlite/ok.sql", "schemas/s.sql"}

    # Clean case passes
    assert (
        mod.validate_case_paths(
            [{"id": "ok", "sql_file": "cases/sqlite/ok.sql", "schema": "schemas/s.sql"}],
            bench,
            recorded,
        )
        == []
    )
    # 1. Absolute path
    errs = mod.validate_case_paths(
        [{"id": "abs", "sql_file": str(outside), "schema": "schemas/s.sql"}],
        bench,
        recorded,
    )
    assert errs and "relative path" in errs[0]
    # 2. .. traversal
    errs = mod.validate_case_paths(
        [{"id": "dotdot", "sql_file": "../../outside.sql", "schema": "schemas/s.sql"}],
        bench,
        recorded,
    )
    assert errs and ".." in errs[0]
    # 3. Symlink pointing outside
    errs = mod.validate_case_paths(
        [{"id": "sym", "sql_file": "cases/sqlite/link.sql", "schema": "schemas/s.sql"}],
        bench,
        recorded | {"cases/sqlite/link.sql"},
    )
    assert errs and "symlink" in errs[0]
    # 4. File inside benchmarks/catch/ not listed in SHA256SUMS
    errs = mod.validate_case_paths(
        [{"id": "unlisted", "sql_file": "cases/sqlite/unlisted.sql", "schema": "schemas/s.sql"}],
        bench,
        recorded,
    )
    assert errs and "SHA256SUMS" in errs[0]


def test_cleanup_and_env_hygiene_l5(monkeypatch, tmp_path):
    """L5: admin DSNs popped from child env; Ctrl-C during readiness stops container."""
    mod = _runner()
    monkeypatch.setenv("TRUEQUERY_BENCH_PG_DSN", "postgresql://admin:secret@127.0.0.1/pg")
    monkeypatch.setenv("TRUEQUERY_BENCH_MYSQL_DSN", "mysql://root:secret@127.0.0.1/my")
    env = mod._isolated_env(tmp_path / "xdg", {"TQ_BENCH_PG_DSN": "postgresql://ro@127.0.0.1/db"})
    assert "TRUEQUERY_BENCH_PG_DSN" not in env
    assert "TRUEQUERY_BENCH_MYSQL_DSN" not in env
    assert env["TQ_BENCH_PG_DSN"] == "postgresql://ro@127.0.0.1/db"

    stopped: list[str] = []
    monkeypatch.setattr(mod, "_stop_docker", lambda name: stopped.append(name))

    calls = {"n": 0}

    def _fake_run(cmd, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return subprocess.CompletedProcess(cmd, 0)
        raise KeyboardInterrupt()

    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    with pytest.raises(KeyboardInterrupt):
        mod._start_docker_postgres()
    assert len(stopped) == 1 and stopped[0].startswith("tq-bench-pg-")

    # Schema error inside _PostgresFixture cleans up the created database & role.
    executed: list[str] = []

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            executed.append(sql)
            if "BROKEN SQL" in sql:
                raise RuntimeError("schema failed")

            class _Cur:
                def fetchone(self):
                    return ("16.16",)

            return _Cur()

    import types

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.OperationalError = OSError
    fake_psycopg.connect = lambda dsn, autocommit=True: _FakeConn()
    fake_conninfo = types.ModuleType("psycopg.conninfo")
    fake_conninfo.make_conninfo = lambda dsn, **kw: dsn
    monkeypatch.setitem(mod.sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(mod.sys.modules, "psycopg.conninfo", fake_conninfo)

    with pytest.raises(RuntimeError, match="schema failed"):
        mod._PostgresFixture("postgresql://admin@127.0.0.1/postgres", "BROKEN SQL;")
    assert any(s.startswith('DROP DATABASE IF EXISTS "tq_bench_') for s in executed)
    assert any(s.startswith("DROP ROLE IF EXISTS tqb_ro_") for s in executed)


def test_timeout_and_review_exit_code_become_case_error(monkeypatch, tmp_path):
    """Item 6: TimeoutExpired and unexpected review exit code mark only that case ERROR."""
    mod = _runner()

    def _timeout_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, timeout=120)

    monkeypatch.setattr(mod.subprocess, "run", _timeout_run)
    code, payload, stderr = mod._run_truequery(["truequery"], ["review"], tmp_path, {})
    assert code == -1
    assert payload is None
    assert "timed out" in stderr

    # Unexpected exit code from review on a DB case -> ERROR for that case.
    def _fake_run_tq(cmd, args, cwd, env, *, timeout=120):
        if args and args[0] == "review":
            return 3, None, "review crashed"
        return 0, {"static_findings": [], "result_checks": []}, ""

    monkeypatch.setattr(mod, "_run_truequery", _fake_run_tq)
    cases = [c for c in mod.load_cases() if c["id"] == "sqlite_fanout_01_clean"]
    status, res, _, _ = mod._run_db_cases(
        "sqlite", cases, ["truequery"], tmp_path / "xdg", allow_docker=False
    )
    assert status == "run"
    assert len(res) == 1
    assert res[0]["outcome"] == "ERROR"
    assert "review exited 3" in res[0]["stderr"]


def test_clean_flag_wording_in_table_and_details():
    """Item 8: postgres_null_01_clean worded as flagged by design; dbt_null_01_clean as false alarm."""
    mod = _runner()
    cases = {c["id"]: c for c in mod.load_cases()}
    pg_note = mod._clean_flag_note(cases["postgres_null_01_clean"], "FALSE_ALARM")
    dbt_note = mod._clean_flag_note(cases["dbt_null_01_clean"], "FALSE_ALARM")
    assert pg_note == "flagged by design (the check's documented scope: docs/checker.md)"
    assert dbt_note == "false alarm"

    fake_report = {
        "versions": {"truequery": "0.5.0", "commit": "abc1234", "python": "3.12.12",
                     "sqlite": "3.50.4", "sqlglot": "30.22.0", "duckdb": "2.0.1",
                     "postgres": "16.16", "mysql": "not run"},
        "total_frozen_planted": 0,
        "total_frozen_clean": 2,
        "target_counts": {t: {"planted": 0, "clean": 1 if t in ("postgres", "dbt") else 0}
                          for t in mod.TARGETS},
        "target_status": {t: "run" if t in ("postgres", "dbt") else "not run" for t in mod.TARGETS},
        "target_reasons": {"sqlite": "excluded by --targets", "duckdb": "excluded by --targets",
                           "mysql": "excluded by --targets"},
        "results": [
            {
                "id": "postgres_null_01_clean", "target": "postgres",
                "mistake_class": "null_semantics", "label": "clean",
                "tricky_control": False, "in_truequery_scope": True,
                "added_after_first_run": False, "expected_rules": [],
                "exit_code": 1, "outcome": "FALSE_ALARM",
                "clean_flag_note": pg_note, "rules": ["result/null-input-column"],
                "not_checked": [], "stderr": "",
            },
            {
                "id": "dbt_null_01_clean", "target": "dbt",
                "mistake_class": "null_semantics", "label": "clean",
                "tricky_control": True, "in_truequery_scope": True,
                "added_after_first_run": True, "expected_rules": [],
                "exit_code": 1, "outcome": "FALSE_ALARM",
                "clean_flag_note": dbt_note, "rules": ["sql/not-in-nullable-subquery"],
                "not_checked": [], "stderr": "",
            },
        ],
    }
    table = mod.render_table(fake_report, details=True)
    assert "Flagged clean cases (counted in FalseAlarm)" in table
    assert "postgres_null_01_clean: flagged by design (the check's documented scope: docs/checker.md)" in table
    assert "dbt_null_01_clean: false alarm" in table


def test_report_order_blind_first_then_main_then_set_b():
    """Owner reporting decisions: Blind set (40 cases, 2027-01-01) prints first
    (with InScope pairs and AdvNotes), Main set (written by the TrueQuery team)
    prints second with totals excluding Blind set and Set B, and Set B prints
    third (not blind, excluded from public numbers, with timing note)."""
    mod = _runner()
    row_blind = {
        "id": "blind3_sqlite_03_planted", "target": "sqlite",
        "mistake_class": "fx_join_missing_key_fanout", "label": "planted",
        "tricky_control": False, "in_truequery_scope": True,
        "added_after_first_run": True, "case_set": "blind_2027_01_01",
        "expected_rules": ["result/join-fanout"], "exit_code": 1,
        "outcome": "CAUGHT", "clean_flag_note": "",
        "rules": ["result/join-fanout"], "advisory_rules": [],
        "advisory_only": False, "not_checked": [], "stderr": "",
    }
    row_set_b = {
        "id": "blind_duckdb_03_planted", "target": "duckdb",
        "mistake_class": "avg-case-without-else", "label": "planted",
        "tricky_control": False, "in_truequery_scope": False,
        "added_after_first_run": True, "case_set": "set_b",
        "expected_rules": [], "exit_code": 0,
        "outcome": "MISSED", "clean_flag_note": "",
        "rules": [], "advisory_rules": ["sql/case-without-else-in-aggregate"],
        "advisory_only": True, "not_checked": [], "stderr": "",
    }
    row_main = {
        "id": "sqlite_fanout_01_planted", "target": "sqlite",
        "mistake_class": "join_fanout", "label": "planted",
        "tricky_control": False, "in_truequery_scope": True,
        "added_after_first_run": False, "case_set": "main",
        "expected_rules": ["result/join-fanout"], "exit_code": 1,
        "outcome": "CAUGHT", "clean_flag_note": "",
        "rules": ["result/join-fanout"], "advisory_rules": [],
        "advisory_only": False, "not_checked": [], "stderr": "",
    }
    zero_t = {t: {"planted": 0, "clean": 0} for t in mod.TARGETS}
    report = {
        "versions": {"truequery": "0.5.1", "commit": "abc1234", "python": "3.12.12",
                     "sqlite": "3.50.4", "sqlglot": "30.22.0", "duckdb": "2.0.1",
                     "postgres": "not run", "mysql": "not run"},
        "blind_2027_01_01_counts": {"planted": 1, "clean": 0, "by_target": {**zero_t, "sqlite": {"planted": 1, "clean": 0}}},
        "set_b_counts": {"planted": 1, "clean": 0, "by_target": {**zero_t, "duckdb": {"planted": 1, "clean": 0}}},
        "total_frozen_planted": 1,
        "total_frozen_clean": 0,
        "target_counts": {**zero_t, "sqlite": {"planted": 1, "clean": 0}},
        "target_status": {t: "run" if t in ("sqlite", "duckdb") else "not run" for t in mod.TARGETS},
        "target_reasons": {},
        "results_by_set": {
            "blind_2027_01_01": [row_blind],
            "set_b": [row_set_b],
            "main": [row_main],
        },
        "results": [row_blind, row_set_b, row_main],
    }
    table = mod.render_table(report, details=True)
    idx_blind = table.index("\nBlind set (40 cases, 2027-01-01) — reported first and apart\n")
    idx_main = table.index("\nMain set (written by the TrueQuery team) — By target\n")
    idx_set_b = table.index("\nSet B (16 cases by a second writer, not blind: see the addendum)\n")
    assert idx_blind < idx_main < idx_set_b
    assert "InScope" in table
    assert "AdvNotes" in table
    assert "benchmarks/catch/blind/README.md" in table
    assert "scope labels set by the builder after the cases were written; not frozen before the first run." in table
    assert "scope labels frozen before any run (see blind/README.md)." in table
    assert "advisories=sql/case-without-else-in-aggregate" in table


def test_blind_readme_hashes_and_transcript_match_files_byte_for_byte(tmp_path):
    """Every sha256 in benchmarks/catch/blind/README.md (46 frozen case/schema/rule/verify
    files plus blind-writer-transcript.jsonl) matches the file on disk byte for byte,
    and changing even 1 byte in any file fails verify_hashes()."""
    mod = _runner()
    blind_dir = BENCH / "blind"
    readme = blind_dir / "README.md"
    assert readme.is_file()

    hashes = mod.parse_blind_readme_hashes(blind_dir)
    assert "blind-writer-transcript.jsonl" in hashes
    # 46 frozen files (40 SQL + 2 schemas + cases.yaml + RULES.md + VERIFY.md + verify.py) + 1 transcript = 47
    assert len(hashes) == 47
    for rel, expected in sorted(hashes.items()):
        fpath = blind_dir / rel
        assert fpath.is_file(), f"missing blind file: {rel}"
        actual = hashlib.sha256(fpath.read_bytes()).hexdigest()
        assert actual == expected, f"sha256 mismatch for blind/{rel}: {actual} != {expected}"

    # Verify a 1-byte change in any blind SQL file, cases.yaml, or transcript fails verify_hashes().
    for tamper_rel in (
        "cases/sqlite/blind3_sqlite_01_planted.sql",
        "cases.yaml",
        "blind-writer-transcript.jsonl",
    ):
        copy_dir = tmp_path / f"tamper_{Path(tamper_rel).stem}"
        shutil.copytree(BENCH, copy_dir)
        assert mod.verify_hashes(copy_dir) == []
        target = copy_dir / "blind" / tamper_rel
        data = bytearray(target.read_bytes())
        data[-1] = (data[-1] + 1) % 256
        target.write_bytes(bytes(data))
        problems = mod.verify_hashes(copy_dir)
        assert any(f"blind hash mismatch: blind/{tamper_rel}" in p for p in problems), problems


def test_blind_labels_set_b_owner_decisions_and_readme_link():
    mod = _runner()
    labels = mod.parse_blind_readme_labels(BENCH / "blind")
    assert len(labels) == 20
    in_scope_pairs = [k for k, (flag, _) in labels.items() if flag]
    assert len(in_scope_pairs) == 7
    assert sum(1 for k in in_scope_pairs if k.startswith("blind3_sqlite_")) == 6
    assert sum(1 for k in in_scope_pairs if k.startswith("blind3_duckdb_")) == 1

    # Owner decision 4: blind_duckdb_03 is out of scope (advisory-only rule).
    by_id = {c["id"]: c for c in mod.load_cases()}
    for cid in ("blind_duckdb_03_planted", "blind_duckdb_03_clean"):
        assert by_id[cid]["in_truequery_scope"] is False
        assert by_id[cid]["expected_rules"] == []

    # Advisory-only findings are excluded from _extract_rules, captured by _extract_advisories,
    # and never count as CAUGHT.
    payload = {
        "static_findings": [
            {"rule": "sql/case-without-else-in-aggregate", "severity": "advisory"}
        ],
        "result_checks": [],
    }
    assert mod._extract_rules("duckdb", payload) == []
    assert mod._extract_advisories("duckdb", payload) == ["sql/case-without-else-in-aggregate"]
    assert mod._score_case("planted", 0, [], ["sql/case-without-else-in-aggregate"]) == "MISSED"

    # Main catch README links Set B's methodology note to blind/README.md.
    main_readme = (BENCH / "README.md").read_text(encoding="utf-8")
    assert "[`blind/README.md`](blind/README.md)" in main_readme


def test_blind_labels_match_readme_table_for_both_planted_and_clean():
    """Item 4 & 6: independently parse blind/README.md's labels table and assert
    every one of the 40 loaded blind cases (both planted and clean) carries its
    pair's exact in_truequery_scope and expected_rules, and that NotChecked
    counts clean cases whose pair's expected rule was not_applicable."""
    import re

    mod = _runner()
    readme_text = (BENCH / "blind" / "README.md").read_text(encoding="utf-8")
    expected_from_readme: dict[str, tuple[bool, list[str]]] = {}
    for line in readme_text.splitlines():
        m = re.match(r"^\|\s*`(blind3_[^`]+)`\s*\|\s*(yes|no)\s*\|\s*([^|]+?)\s*\|", line.strip())
        if not m:
            continue
        pair_id = m.group(1)
        in_scope = m.group(2) == "yes"
        cell = m.group(3).strip()
        rules = [] if cell.lower() == "none" else re.findall(r"`([^`]+)`", cell)
        expected_from_readme[pair_id] = (in_scope, rules)

    assert len(expected_from_readme) == 20
    blind_cases = [c for c in mod.load_cases() if mod._case_set(c) == "blind_2027_01_01"]
    assert len(blind_cases) == 40
    for case in blind_cases:
        pair_id = re.sub(r"_(planted|clean)$", "", case["id"])
        exp_scope, exp_rules = expected_from_readme[pair_id]
        assert case["in_truequery_scope"] is exp_scope, case["id"]
        assert case["expected_rules"] == exp_rules, case["id"]

    # Clean case whose pair's expected rule is not_applicable is counted in NotChecked.
    payload = {
        "result_checks": [
            {"rule": "result/join-fanout", "status": "not_applicable", "why": "expression spans tables"}
        ]
    }
    clean_case = next(c for c in blind_cases if c["id"] == "blind3_sqlite_03_clean")
    assert clean_case["expected_rules"] == ["result/join-fanout"]
    nc = mod._extract_not_checked("sqlite", payload, clean_case["expected_rules"])
    assert any("result/join-fanout" in item for item in nc)


def test_no_private_paths_or_commits_in_public_benchmark_files():
    """Item 3 & 7: no private repo paths, internal filenames, or private
    eval commits appear in reader-visible benchmark files or runner output."""
    forbidden = (
        "truequery-evals",
        "cc_wkdir",
        "REVIEW-W5-2",
        "ADDENDUM-2027",
        "W5-2-BLIND",
        "01a90f0",
        "7953371",
        "498799a",
        "ab319ea8",
        "573f8f2",
        "476f249",
        "3a9355c",
        "always matches across machines",
    )
    public_files = (
        BENCH / "README.md",
        BENCH / "CHANGES.md",
        BENCH / "run.py",
        REPO / "CHANGELOG.md",
    )
    for path in public_files:
        text = path.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in text, f"forbidden private ref {needle!r} in {path.name}"


def test_gitattributes_prevents_crlf_hash_mismatch(tmp_path):
    mod = _runner()
    gitattributes = BENCH / ".gitattributes"
    assert gitattributes.is_file()
    assert "* -text" in gitattributes.read_text(encoding="utf-8")

    # Clone this repo with core.autocrlf=true (simulating Windows checkout)
    # and verify every frozen hash still passes.
    clone_dir = tmp_path / "crlf-clone"
    subprocess.run(
        [
            "git",
            "-c",
            "core.autocrlf=true",
            "clone",
            "--no-hardlinks",
            str(REPO),
            str(clone_dir),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert mod.verify_hashes(clone_dir / "benchmarks" / "catch") == []


# The 20 frozen scope labels (evals LABELS.yaml, sha256 37c6b35d…, set before any run on the cases).
# Kept here as a second copy, so a change to blind/README.md's table can't pass by checking the README
# against itself.
FROZEN_BLIND_LABELS = {
    "blind3_sqlite_01": (False, []),
    "blind3_sqlite_02": (False, []),
    "blind3_sqlite_03": (True, ["result/join-fanout"]),
    "blind3_sqlite_04": (True, ["result/join-fanout"]),
    "blind3_sqlite_05": (True, ["sql/not-in-nullable-subquery", "result/empty-result"]),
    "blind3_sqlite_06": (True, ["sql/between-date-on-timestamp"]),
    "blind3_sqlite_07": (True, ["sql/integer-division-truncation"]),
    "blind3_sqlite_08": (True, ["sql/left-join-null-rejecting-where"]),
    "blind3_sqlite_09": (False, []),
    "blind3_sqlite_10": (False, []),
    "blind3_duckdb_01": (False, []),
    "blind3_duckdb_02": (False, []),
    "blind3_duckdb_03": (False, []),
    "blind3_duckdb_04": (False, []),
    "blind3_duckdb_05": (False, []),
    "blind3_duckdb_06": (False, []),
    "blind3_duckdb_07": (False, []),
    "blind3_duckdb_08": (False, []),
    "blind3_duckdb_09": (True, ["sql/count-star-after-left-join"]),
    "blind3_duckdb_10": (False, []),
}


def test_blind_readme_bytes_are_pinned():
    """R6-B1: the README that holds the labels is the approved copy, byte for byte."""
    mod = _runner()
    readme = BENCH / "blind" / "README.md"
    assert hashlib.sha256(readme.read_bytes()).hexdigest() == mod.BLIND_README_SHA256


def test_blind_labels_equal_the_frozen_copy():
    """R6-B1: what the runner reads, and every blind case, equals the frozen labels."""
    import re

    mod = _runner()
    assert mod.parse_blind_readme_labels(BENCH / "blind") == FROZEN_BLIND_LABELS
    blind_cases = [c for c in mod.load_cases() if mod._case_set(c) == "blind_2027_01_01"]
    assert len(blind_cases) == 40
    for case in blind_cases:
        pair_id = re.sub(r"_(planted|clean)$", "", case["id"])
        assert (case["in_truequery_scope"], case["expected_rules"]) == FROZEN_BLIND_LABELS[pair_id], case["id"]


def test_swapped_label_fails_verify_hashes(tmp_path):
    """R6-B1: the round-5 review's swap (sqlite_07 to no, sqlite_10 to yes) is refused."""
    mod = _runner()
    copy = tmp_path / "catch"
    shutil.copytree(BENCH, copy)
    readme = copy / "blind" / "README.md"
    text = readme.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    swapped = 0
    for i, line in enumerate(lines):
        if line.startswith("| `blind3_sqlite_07`"):
            cells = line.split("|")
            cells[2], cells[3] = " no ", " none "
            lines[i] = "|".join(cells)
            swapped += 1
        elif line.startswith("| `blind3_sqlite_10`"):
            cells = line.split("|")
            cells[2], cells[3] = " yes ", " `sql/integer-division-truncation` "
            lines[i] = "|".join(cells)
            swapped += 1
    assert swapped == 2
    readme.write_text("".join(lines), encoding="utf-8")
    problems = mod.verify_hashes(copy)
    assert any("blind/README.md" in p for p in problems), problems
    assert mod.parse_blind_readme_labels(copy / "blind") != FROZEN_BLIND_LABELS


def test_workflow_never_prints_or_uploads_result_tables():
    """R6-B2 (owner, 2027-01-01): the public CI log carries only pass/fail, sha256 and the versions line."""
    wf = (REPO / ".github" / "workflows" / "catch-bench.yml").read_text(encoding="utf-8")
    assert "upload-artifact" not in wf
    assert "tee " not in wf and "| tee" not in wf
    assert "diff " not in wf
    assert not any(line.strip().startswith(("cat ", "head ", "tail ", "less ", "more ")) for line in wf.splitlines())
    for line in wf.splitlines():
        if "run.py" in line and "--verify-hashes" not in line:
            assert ">" in line, f"run.py output must go to a file, not the log: {line.strip()}"
    assert "EXPECTED-LOCAL-OUTPUT.sha256" in wf


def test_expected_local_output_hash_is_recorded():
    """R6-B2: the Mac's hash of the local-target output (below the Versions line) is committed."""
    text = (BENCH / "EXPECTED-LOCAL-OUTPUT.sha256").read_text(encoding="utf-8")
    digest = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert len(digest) == 1 and len(digest[0].strip()) == 64
