"""Tests for the W5-2 catch benchmark runner (fast unmodified subset + unit tests)."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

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


def test_runner_deterministic_on_three_cases(capsys):
    mod = _runner()
    # Three unmodified SQLite cases so unit tests stay fast and touch no
    # post-run-edited cases.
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
    assert "By scope (targets run)" in first
    assert "in_scope (default-on)" in first
    assert "out_of_scope" in first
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


def test_scoring_and_not_checked_extraction():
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

    # dbt Not checked extraction from TrueQuery receipt JSON
    dbt_payload = {
        "receipt": {
            "not_checked": {
                "unparsed_files": [],
                "recall_limits": [
                    "integer division between columns: column types aren't known from files alone"
                ],
                "data": "no data read",
                "metadata": "no adapter",
            }
        }
    }
    assert mod._extract_not_checked("dbt", dbt_payload, []) == [
        "integer division between columns: column types aren't known from files alone"
    ]

    # DB target Not checked extraction: not_verified & expected not_applicable
    db_payload = {
        "result_checks": [
            {"rule": "result/duplicate-output-grain", "status": "not_applicable", "why": "no grain"},
            {"rule": "result/join-fanout", "status": "not_verified", "why": "timeout"},
            {"rule": "result/empty-result", "status": "pass", "why": "3 rows"},
        ]
    }
    assert mod._extract_not_checked("sqlite", db_payload, ["result/join-fanout"]) == [
        "result/join-fanout: timeout"
    ]
    # Normal not_applicable on an unrelated check (no grain given) is not counted
    db_clean_payload = {
        "result_checks": [
            {"rule": "result/duplicate-output-grain", "status": "not_applicable", "why": "no grain"},
            {"rule": "result/join-fanout", "status": "pass", "why": "no fanout"},
        ]
    }
    assert mod._extract_not_checked("sqlite", db_clean_payload, ["result/join-fanout"]) == []


def test_docker_failure_returns_not_run_without_traceback(monkeypatch, capsys):
    mod = _runner()
    monkeypatch.delenv("TRUEQUERY_BENCH_PG_DSN", raising=False)
    monkeypatch.setattr(mod, "_docker_available", lambda: True)

    def _boom():
        raise subprocess.CalledProcessError(125, ["docker", "run"])

    monkeypatch.setattr(mod, "_start_docker_postgres", _boom)

    rc = mod.main(["--targets", "postgres", "--details"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert err == ""
    assert "Traceback" not in out
    assert "postgres" in out and "not run" in out
    assert "postgres_fanout_01_planted" in out
    assert "not run" in out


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
