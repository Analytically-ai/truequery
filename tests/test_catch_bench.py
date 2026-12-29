"""Tests for the W5-2 catch benchmark runner (fast unmodified subset + unit tests)."""

from __future__ import annotations

import importlib.util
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
    assert sum(1 for c in cases if c["label"] == "planted") >= 40
    assert sum(1 for c in cases if c["label"] == "clean") >= 40
    assert set(c["target"] for c in cases) == set(mod.TARGETS)
    # Every planted case explicitly declares expected_rules (possibly empty).
    for c in cases:
        if c["label"] == "planted":
            assert isinstance(c.get("expected_rules"), list)
    # Post-run replacement pairs are explicitly tagged.
    added = {c["id"] for c in cases if c.get("added_after_first_run")}
    assert {
        "dbt_logic_01_planted",
        "dbt_logic_01_clean",
        "dbt_logic_02_planted",
        "dbt_logic_02_clean",
        "duckdb_math_01_planted",
        "duckdb_math_01_clean",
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
    assert "By scope (targets run)" in first
    assert "in_scope (default-on)" in first
    assert "out_of_scope" in first
    assert "By set (targets run)" in first
    assert "original_frozen" in first
    assert "added_after_first_run" in first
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
    assert "postgres_fanout_01_planted" in out


def test_schema_error_raises_instead_of_not_run(monkeypatch):
    mod = _runner()
    monkeypatch.setenv("TRUEQUERY_BENCH_PG_DSN", "postgresql://fake/db")

    class _BadSchemaFixture:
        def __init__(self, admin_dsn: str, schema_sql: str) -> None:
            raise ValueError("syntax error in schema.sql")

    monkeypatch.setattr(mod, "_PostgresFixture", _BadSchemaFixture)
    with pytest.raises(ValueError, match="syntax error in schema.sql"):
        mod.run_benchmark(targets=("postgres",), allow_docker=False)


def test_truequery_commit_reports_external_when_outside_checkout(monkeypatch, tmp_path):
    mod = _runner()
    ext_pkg = tmp_path / "site-packages" / "truequery"
    ext_pkg.mkdir(parents=True)
    init_py = ext_pkg / "__init__.py"
    init_py.write_text("", encoding="utf-8")

    class _FakeSpec:
        origin = str(init_py)

    monkeypatch.setattr(mod.importlib.util, "find_spec", lambda name: _FakeSpec())
    assert mod._truequery_commit() == "external"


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
