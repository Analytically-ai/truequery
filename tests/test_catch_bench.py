"""Tests for the W5-2 catch benchmark runner (fast subset of 3 cases)."""

from __future__ import annotations

import importlib.util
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


def test_runner_deterministic_on_three_cases(capsys):
    mod = _runner()
    subset = [
        "--no-docker",
        "--cases",
        "sqlite_fanout_01_planted,sqlite_fanout_01_clean,dbt_logic_01_planted",
    ]
    assert mod.main(subset) == 0
    first, err1 = capsys.readouterr()
    assert err1 == ""

    assert mod.main(subset) == 0
    second, err2 = capsys.readouterr()
    assert err2 == ""

    assert first == second
    assert "TrueQuery Catch Benchmark" in first
    assert "postgres" in first and "not run" in first
    assert "mysql" in first and "not run" in first


def test_runner_verify_hashes_flag(capsys):
    mod = _runner()
    assert mod.main(["--verify-hashes"]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert out.strip() == "SHA256SUMS OK"
