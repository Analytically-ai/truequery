"""W3-4 round 6 (owner, 2026-12-29): until W3-4b, a `COUNT(*)` over an
outer join that only a declared key (a contract, a dbt test) keeps quiet is
a warning, not only a receipt line.

- `verify --query` puts "cleared by a declared key, not checked against the
  data" in its Warning section (text and `--json`'s `warnings`), beside the
  receipt's Not checked line; the exit code doesn't change.
- The hook says it at the end of the turn (Stop), once per file text, never
  blocking; per edit it stays as on W2-7 (nothing new).
- Never when nothing would have been flagged, and never with no key, a
  database key or a measured key (the finding is raised instead).
"""

from __future__ import annotations

import json

import pytest

from test_w3_4_hook_stop import hook, session_with
from test_w3_4_measured_keys import run
from test_w3_4_split_count_star import COUNT_STAR, LINE, SHAPES, shop

SOURCE = {"contract": "a contract", "dbt": "a dbt test"}
# The rule doesn't fire: the kept side's column is counted, not COUNT(*).
NOTHING_TO_CLEAR = ("SELECT c.region_code, MAX(r.name) AS region, COUNT(c.cust_code) AS n "
                    "FROM customers c LEFT JOIN regions r ON r.rcode = c.region_code "
                    "GROUP BY c.region_code\n")


def warned(keys: str, rel: str = "q.sql") -> str:
    return f"{COUNT_STAR} on {rel}:1 (key regions (rcode) from {SOURCE[keys]}): {LINE}"


def warning_lines(text: str) -> list[str]:
    return [x for x in text.splitlines() if x.startswith("Warning ")]


def stop_warnings(text: str) -> list[str]:
    return [x for x in text.replace("\\n", "\n").splitlines()
            if "[TrueQuery]" in x and LINE in x]


# -- verify --query -----------------------------------------------------------------------

@pytest.mark.parametrize("keys", ["contract", "dbt"])
def test_verify_shows_the_declared_clear_as_a_warning(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    (root / "q.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql")
    assert code == 0, out + err
    warn = warning_lines(out)
    assert len(warn) == 1 and warned(keys) in warn[0], out
    # The receipt's line stays beside it.
    assert [x for x in out.splitlines()
            if x.startswith("Not checked") and warned(keys) in x], out
    # The warning is in the receipt, after its title.
    receipt = out.split("TrueQuery receipt", 1)[1]
    assert warned(keys) in receipt.split("Checked", 1)[0], out


@pytest.mark.parametrize("keys", ["contract", "dbt"])
def test_verify_json_lists_the_warning(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    (root / "q.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql", "--json")
    doc = json.loads(out)
    assert code == 0 and doc["exit_code"] == 0, out + err
    assert [w for w in doc["warnings"] if warned(keys) in w], doc["warnings"]
    assert doc["declared_clears"] == [warned(keys).split(": cleared")[0]], doc


@pytest.mark.parametrize("keys", ["contract", "dbt"])
def test_verify_json_with_rows_keeps_the_warning(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    (root / "q.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql", "--json", "--rows")
    doc = json.loads(out)
    assert [w for w in doc["warnings"] if warned(keys) in w], doc["warnings"]


@pytest.mark.parametrize("keys", ["contract", "dbt", "none"])
def test_verify_says_nothing_when_nothing_would_have_been_flagged(tmp_path, isolated_home,
                                                                 keys):
    root = shop(tmp_path / "s", keys)
    (root / "q.sql").write_text(NOTHING_TO_CLEAR, encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql")
    assert code == 0, out + err
    assert LINE not in out and not warning_lines(out), out
    code, out, err = run(root, "verify", "--query", "q.sql", "--json")
    doc = json.loads(out)
    assert not [w for w in doc["warnings"] if LINE in w] and doc["declared_clears"] == []


@pytest.mark.parametrize("keys", ["none", "database", "measured"])
def test_verify_raises_the_finding_and_no_warning_without_a_declared_key(
        tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    (root / "q.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    code, out, err = run(root, "verify", "--query", "q.sql")
    assert code == 1 and f"[{COUNT_STAR}]" in out, out + err
    assert LINE not in out and not [x for x in warning_lines(out) if COUNT_STAR in x], out
    code, out, err = run(root, "verify", "--query", "q.sql", "--json")
    doc = json.loads(out)
    assert not [w for w in doc["warnings"] if LINE in w], doc["warnings"]


# -- the hook -----------------------------------------------------------------------------

@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
@pytest.mark.parametrize("keys", ["contract", "dbt"])
def test_stop_warns_once_without_blocking(tmp_path, isolated_home, harness, keys):
    root = shop(tmp_path / "s", keys)
    (root / "w.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    out = session_with(root, "w.sql", harness)
    warn = stop_warnings(out)
    assert len(warn) == 1 and warned(keys, "w.sql") in warn[0], out
    assert f"[{COUNT_STAR}]" not in out, out          # no finding
    assert '"decision": "block"' not in out, out      # a warning never blocks
    sid = f"w3-4-stop-{harness}-w.sql"
    again = hook(root, "Stop", sid, harness)          # the same text: said once
    assert not stop_warnings(again), again


@pytest.mark.parametrize("keys", ["contract"])
def test_stop_warns_again_for_a_new_text_of_the_file(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    (root / "w.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    assert stop_warnings(session_with(root, "w.sql"))
    sid = "w3-4-stop-claude-w.sql"
    (root / "w.sql").write_text("-- by region\n" + SHAPES["lookup"], encoding="utf-8")
    hook(root, "PostToolUse", sid, "claude", tool_name="Write",
         tool_input={"file_path": str(root / "w.sql")})
    out = hook(root, "Stop", sid, "claude")
    warn = stop_warnings(out)
    assert len(warn) == 1 and f"{COUNT_STAR} on w.sql:2 " in warn[0], out


@pytest.mark.parametrize("keys", ["contract", "dbt"])
def test_per_edit_says_nothing_new(tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    (root / "w.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    sid = "w3-4-edit"
    hook(root, "SessionStart", sid)
    out = hook(root, "PostToolUse", sid, "claude", tool_name="Write",
               tool_input={"file_path": str(root / "w.sql")})
    assert LINE not in out, out


@pytest.mark.parametrize("keys", ["contract", "dbt", "none"])
def test_stop_says_nothing_when_nothing_would_have_been_flagged(tmp_path, isolated_home,
                                                               keys):
    root = shop(tmp_path / "s", keys)
    (root / "w.sql").write_text(NOTHING_TO_CLEAR, encoding="utf-8")
    out = session_with(root, "w.sql")
    assert LINE not in out and COUNT_STAR not in out, out


@pytest.mark.parametrize("keys", ["none", "database", "measured"])
def test_stop_names_the_finding_and_no_warning_without_a_declared_key(
        tmp_path, isolated_home, keys):
    root = shop(tmp_path / "s", keys)
    (root / "w.sql").write_text(SHAPES["lookup"], encoding="utf-8")
    out = session_with(root, "w.sql")
    assert f"[{COUNT_STAR}]" in out and LINE not in out, out
