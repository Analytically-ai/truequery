"""The loop: session.json records each verify --query run, the retry cap
(3 per target, reset by a new session), the Stop hook's rules (block once,
nudge on edits and on files never run, silent at the cap, overrides never
a pass), and the narrow ignore."""

from __future__ import annotations

import io
import json

import pytest

from truequery import hook
from resultcheck_shop import make_shop, run_cli, write_data_md

pytest.importorskip("duckdb")

FAN = ("SELECT o.user_id, SUM(o.amount) AS revenue FROM orders o JOIN "
       "order_items i ON i.order_id = o.id GROUP BY o.user_id")
FIXED = ("SELECT o.user_id, SUM(o.amount) AS revenue FROM orders o WHERE EXISTS "
         "(SELECT 1 FROM order_items i WHERE i.order_id = o.id) GROUP BY o.user_id")


class Args:
    def __init__(self, harness):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, "project")


@pytest.fixture
def shop(tmp_path):
    # The loop driven by `verify --query` (the hook's own checks off; they
    # are tested in test_hook_result_checks.py and test_hook_stop_guarantee.py).
    root = make_shop(tmp_path, extra="hook_result_checks: false\n")
    (root / "models").mkdir()
    return root


def write(root, sql, name="models/rev.sql"):
    (root / name).write_text(sql + "\n", encoding="utf-8")


def session(root):
    return json.loads((root / ".truequery" / "session.json").read_text())


def hook_event(root, monkeypatch, payload, harness="muse"):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin", lambda timeout=5.0: json.dumps(payload))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(Args(harness))
    text = out.getvalue()
    return json.loads(text) if text.strip() else None


def edit(root, monkeypatch, rel="models/rev.sql", sid="s1"):
    return hook_event(root, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(root / rel)}, "session_id": sid},
        harness="claude")


def stop(root, monkeypatch, harness="muse", sid="s1"):
    return hook_event(root, monkeypatch, {"hook_event_name": "Stop",
                                          "session_id": sid}, harness)


def verify(root, monkeypatch, *argv):
    return run_cli(["verify", "--query", "models/rev.sql", *argv], monkeypatch, root)


def test_three_attempts_then_cap(shop, monkeypatch):
    for i in range(3):
        write(shop, FAN + f" -- try {i}")
        edit(shop, monkeypatch)
        code, out, err = verify(shop, monkeypatch)
        assert code == 1
        entry = session(shop)["result_checks"]["models/rev.sql"]
        assert entry["attempts"] == i + 1
        assert entry["open_findings"] == ["result/join-fanout"]
        assert entry["cap_reached"] is (i == 2)
        assert set(entry) >= {"sql_sha256", "checked_at"}
    assert "retry cap reached (3/3): stop fixing and report the open findings" in out
    assert "retry cap reached (3/3)" in err
    assert stop(shop, monkeypatch) is None  # cap reached: Stop is silent


def test_same_sql_is_not_a_new_attempt(shop, monkeypatch):
    write(shop, FAN)
    verify(shop, monkeypatch)
    verify(shop, monkeypatch)
    assert session(shop)["result_checks"]["models/rev.sql"]["attempts"] == 1


def test_fix_clears_open_findings(shop, monkeypatch):
    write(shop, FAN)
    verify(shop, monkeypatch)
    write(shop, FIXED)
    code, out, _ = verify(shop, monkeypatch)
    entry = session(shop)["result_checks"]["models/rev.sql"]
    assert code == 0 and entry["attempts"] == 2 and entry["open_findings"] == []


def test_new_session_resets_the_cap(shop, monkeypatch):
    for i in range(3):
        write(shop, FAN + f" -- {i}")
        edit(shop, monkeypatch, sid="s1")
        verify(shop, monkeypatch)
    assert session(shop)["result_checks"]["models/rev.sql"]["cap_reached"]
    edit(shop, monkeypatch, sid="s2")  # the next session's first hook event
    assert session(shop)["result_checks"] == {}
    write(shop, FAN + " -- s2")
    verify(shop, monkeypatch)
    entry = session(shop)["result_checks"]["models/rev.sql"]
    assert entry["attempts"] == 1 and entry["cap_reached"] is False


def _age_entry(root, target, minutes):
    """Move a target's last check `minutes` into the past."""
    from datetime import datetime, timedelta, timezone
    path = root / ".truequery" / "session.json"
    data = json.loads(path.read_text())
    then = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    data["result_checks"][target]["checked_at"] = then.replace(
        microsecond=0).isoformat()
    path.write_text(json.dumps(data))


def _cap_ad_hoc(root, monkeypatch, n=3):
    for i in range(n):
        run_cli(["verify", "--sql", FAN + f" -- q{i}"], monkeypatch, root)
    return session(root)["result_checks"]["ad-hoc"]


def test_twenty_ad_hoc_runs_never_show_past_the_cap(shop, monkeypatch):
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    for i in range(20):
        code, out, _ = run_cli(["verify", "--sql", FAN + f" -- q{i}"],
                               monkeypatch, shop)
        shown = min(i + 1, 3)
        assert f"attempt {shown}/3" in out, out
        for n in range(4, 21):
            assert f"{n}/3" not in out
        if i >= 2:
            assert "retry cap reached (3/3)" in out
    assert session(shop)["result_checks"]["ad-hoc"]["attempts"] == 20
    code, out, _ = run_cli(["verify", "--sql", FAN + " -- json", "--json"],
                           monkeypatch, shop)
    assert json.loads(out)["attempt"] == 3


def test_stop_never_shows_past_the_cap(shop, monkeypatch):
    write(shop, FAN)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    path = shop / ".truequery" / "session.json"
    data = json.loads(path.read_text())
    data["result_checks"]["models/rev.sql"].update(attempts=19,
                                                   cap_reached=False)
    path.write_text(json.dumps(data))
    reason = stop(shop, monkeypatch)["reason"]
    assert "attempt 3/3" in reason and "19/3" not in reason


def test_entry_31_minutes_old_resets(shop, monkeypatch):
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    assert _cap_ad_hoc(shop, monkeypatch)["cap_reached"] is True
    _age_entry(shop, "ad-hoc", 31)
    code, out, _ = run_cli(["verify", "--sql", FAN + " -- later"],
                           monkeypatch, shop)
    entry = session(shop)["result_checks"]["ad-hoc"]
    assert entry["attempts"] == 1 and entry["cap_reached"] is False
    assert entry["open_findings"] == ["result/join-fanout"]
    assert "attempt 1/3" in out and "retry cap reached" not in out
    # A hook-less run after the reset counts on from 1.
    run_cli(["verify", "--sql", FAN + " -- later 2"], monkeypatch, shop)
    assert session(shop)["result_checks"]["ad-hoc"]["attempts"] == 2


def test_entry_29_minutes_old_does_not_reset(shop, monkeypatch):
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    _cap_ad_hoc(shop, monkeypatch)
    _age_entry(shop, "ad-hoc", 29)
    code, out, _ = run_cli(["verify", "--sql", FAN + " -- soon"],
                           monkeypatch, shop)
    entry = session(shop)["result_checks"]["ad-hoc"]
    assert entry["attempts"] == 4 and entry["cap_reached"] is True
    assert "attempt 3/3" in out and "retry cap reached (3/3)" in out


def test_idle_reset_clears_open_findings_on_a_pass(shop, monkeypatch):
    from truequery import resultcheck as RC
    old = {"sql_sha256": "a", "attempts": 7, "open_findings": ["x"],
           "cap_reached": True, "checked_at": "2026-11-29T10:00:00+00:00"}
    fresh = RC.record_attempt(old, "b", [], "2026-11-29T10:31:00+00:00")
    assert fresh["attempts"] == 1 and fresh["open_findings"] == []
    assert fresh["cap_reached"] is False
    kept = RC.record_attempt(old, "b", [], "2026-11-29T10:29:00+00:00")
    assert kept["attempts"] == 8
    assert RC.record_attempt({**old, "checked_at": "junk"}, "b", ["x"],
                             "2026-11-29T10:01:00+00:00")["attempts"] == 1


def test_target_help_names_the_ad_hoc_split(shop, monkeypatch, capsys):
    from truequery import cli
    with pytest.raises(SystemExit):
        cli.main(["verify", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "naming ad-hoc queries keeps their retry counts apart" in help_text


def test_stop_blocks_once_on_open_findings(shop, monkeypatch):
    write(shop, FAN)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    out = stop(shop, monkeypatch)
    assert out["decision"] == "block"
    assert ("open result finding on models/rev.sql (attempt 1/3): "
            "result/join-fanout") in out["reason"]
    assert stop(shop, monkeypatch) is None  # once


def test_stop_nudges_when_edited_after_verify(shop, monkeypatch):
    write(shop, FAN)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    write(shop, FIXED)
    edit(shop, monkeypatch)
    out = stop(shop, monkeypatch)
    assert "decision" not in out  # a nudge, never a block
    text = out["hookSpecificOutput"]["additionalContext"]
    assert "changed since its last `truequery verify --query`" in text
    assert stop(shop, monkeypatch) is None


@pytest.mark.parametrize("harness", ["muse", "claude", "codex"])
def test_stop_nudges_once_when_never_run(shop, monkeypatch, harness):
    write(shop, FIXED)
    edit(shop, monkeypatch)
    out = stop(shop, monkeypatch, harness=harness)
    assert "decision" not in out
    assert "wasn't run against the data this session" in \
        out["hookSpecificOutput"]["additionalContext"]
    assert stop(shop, monkeypatch, harness=harness) is None


def test_no_connection_no_change(tmp_path, monkeypatch):
    (tmp_path / "models").mkdir()
    write(tmp_path, FIXED)
    edit(tmp_path, monkeypatch)
    assert stop(tmp_path, monkeypatch) is None


def test_clean_verify_stop_silent(shop, monkeypatch):
    write(shop, FIXED)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    assert stop(shop, monkeypatch) is None


def test_narrow_ignore_is_an_override_not_a_pass(shop, monkeypatch):
    write(shop, FAN)
    edit(shop, monkeypatch)
    code, out, err = run_cli(["ignore", "add", "result/join-fanout",
                              "models/rev.sql:1", "--reason", "user: per-item"],
                             monkeypatch, shop)
    assert code == 0, err
    code, out, _ = verify(shop, monkeypatch)
    assert code == 0
    assert ("Ignored      result/join-fanout on models/rev.sql (ignored: user: "
            "per-item, added with truequery ignore add; an override, not a "
            "pass)") in out
    assert "(ignored: user: per-item, added with truequery ignore add)" in out
    assert "user's request" not in out
    entry = session(shop)["result_checks"]["models/rev.sql"]
    assert entry["open_findings"] == [] and entry["overridden"] == ["result/join-fanout"]
    out = stop(shop, monkeypatch)
    assert "ignored by an override, not fixed" in \
        out["hookSpecificOutput"]["additionalContext"]


def test_allow_result_for_ad_hoc(shop, monkeypatch):
    code, out, _ = run_cli(["verify", "--sql", FAN, "--allow-result",
                            "result/join-fanout"], monkeypatch, shop)
    assert code == 0
    assert ("Ignored      result/join-fanout on ad-hoc (ignored: --allow-result "
            "was passed; an override, not a pass)") in out
    code, _, err = run_cli(["verify", "--sql", FAN, "--allow-result", "sql/x"],
                           monkeypatch, shop)
    assert code == 2
    write(shop, FAN)
    code, _, err = verify(shop, monkeypatch, "--allow-result", "result/join-fanout")
    assert code == 2 and "ignore add" in err


def test_target_keys(shop, monkeypatch):
    run_cli(["verify", "--sql", FAN], monkeypatch, shop)
    run_cli(["verify", "--sql", FAN, "--target", "rev"], monkeypatch, shop)
    run_cli(["verify", "--sql", "SELECT 1 AS x", "--dataset", "orders",
             "--grain", "x"], monkeypatch, shop)
    assert set(session(shop)["result_checks"]) == {"ad-hoc", "rev", "orders"}


def test_session_link_not_followed(shop, monkeypatch, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (shop / ".truequery").mkdir(exist_ok=True)
    (shop / ".truequery" / "session.json").symlink_to(outside / "s.json")
    code, out, err = run_cli(["verify", "--sql", FAN], monkeypatch, shop)
    assert code == 1 and "session.json not written" in err
    assert not (outside / "s.json").exists()


def test_stop_never_imports_adapters(shop, monkeypatch):
    import sys
    write(shop, FAN)
    edit(shop, monkeypatch)
    verify(shop, monkeypatch)
    for name in [m for m in sys.modules if m.startswith("truequery.adapters")]:
        monkeypatch.delitem(sys.modules, name)
    stop(shop, monkeypatch)
    assert not [m for m in sys.modules if m.startswith("truequery.adapters")]
    write_data_md(shop)


# -- fix round 2: context lists the connection's tables ---------------------------
def _context(monkeypatch, root, *argv):
    code, out, err = run_cli(["context", *argv], monkeypatch, root)
    lines = [l for l in out.splitlines() if l.startswith("TABLES on")]
    return code, lines, err


@pytest.mark.parametrize("default,kind", [("duck", "duckdb"), ("lite", "sqlite")])
def test_context_lists_tables(tmp_path, monkeypatch, default, kind):
    shop = make_shop(tmp_path, default=default)
    code, lines, _ = _context(monkeypatch, shop)
    assert code == 0 and len(lines) == 1
    assert lines[0].startswith(f"TABLES on {default} ({kind}): order_items(")
    assert "orders(id integer key, user_id integer, amount integer" in lines[0]
    assert "order_items(order_id integer key, sku " in lines[0]
    assert "qty integer" in lines[0]
    for value in ("Ann", "5000", "/home"):  # catalog only: no data values
        assert value not in lines[0]


def test_context_tables_narrowed_by_target(tmp_path, monkeypatch):
    shop = make_shop(tmp_path)
    (shop / "q.sql").write_text("SELECT * FROM orders\n", encoding="utf-8")
    _, lines, _ = _context(monkeypatch, shop, "--target", "q.sql")
    assert lines and "orders(" in lines[0] and "users(" not in lines[0]


def test_context_catalog_unreadable_never_fails(tmp_path, monkeypatch):
    shop = make_shop(tmp_path)
    (shop / "data" / "shop.duckdb").unlink()
    (shop / "data" / "shop.duckdb").write_text("not a database", encoding="utf-8")
    code, lines, _ = _context(monkeypatch, shop)
    assert code == 0 and lines == [
        "TABLES on duck (duckdb): the catalog couldn't be read; check the "
        "connection's path in DATA.md"]


def test_context_postgres_without_its_dsn_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("TRUEQUERY_TEST_PG", raising=False)
    shop = make_shop(tmp_path, default="pg")
    code, lines, _ = _context(monkeypatch, shop)
    assert code == 0 and len(lines) == 1
    assert lines[0].startswith("TABLES on pg (postgres): not read: the "
                               "environment variable TRUEQUERY_TEST_PG isn't set")


def test_context_caps_at_50_tables(tmp_path, monkeypatch):
    import duckdb
    shop = make_shop(tmp_path)
    con = duckdb.connect(str(shop / "data" / "shop.duckdb"))
    for i in range(60):
        con.execute(f"CREATE TABLE t{i:02d} (id INTEGER)")
    con.close()
    _, lines, _ = _context(monkeypatch, shop)
    assert lines[0].endswith(", … and 14 more: pass --target to narrow")
