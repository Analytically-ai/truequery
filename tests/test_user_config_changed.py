"""The receipt flags a change to the user's own config during a session.

`allow_write_role`, `mysql_functions` and the rule settings live only in
the user config (`~/.config/truequery/config.yaml`, or under
`$XDG_CONFIG_HOME`), outside the repo. An agent that can write files could
edit it to switch a safety check off. At a session's first hook event the
hook keeps a fingerprint of it (hashes and top-level key names, never its
text); `review`, `verify --query`, the end of the turn and the MCP tools'
first line name the settings that changed since. With no hook session
there is nothing to compare with, and nothing is said."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest
import yaml

from resultcheck_shop import make_shop, run_cli
from truequery import hook
from truequery import report as RP
from truequery import settings as S

SQL = "SELECT id, amount FROM orders"


def label() -> str:
    """The config's path as messages show it (`~` for home; the OS's own
    separators), computed as the code does, with the test's HOME/XDG."""
    return S.user_config_label()


TAIL = "Check that you made this change yourself."
TAILS = "Check that you made these changes yourself."
SINCE = "since the last agent session started"
# Values that must never be printed or kept in the project.
SECRET_FOLDER = "/private/secret-folder-xyz/shop"
SECRET_FN = "secret_fn_q7"


@pytest.fixture
def shop(tmp_path):
    root = make_shop(tmp_path / "p", default="lite", duck=False)
    (root / "models").mkdir()
    (root / "models" / "q.sql").write_text(SQL + "\n", encoding="utf-8")
    return root


def config_path() -> Path:
    return Path(os.environ["XDG_CONFIG_HOME"]) / "truequery" / "config.yaml"


def write_config(data) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = data if isinstance(data, str) else yaml.safe_dump(data)
    path.write_text(text, encoding="utf-8")
    return path


class Args:
    def __init__(self, harness="claude"):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, "project")


def hook_event(root, monkeypatch, payload, sid="s1"):
    payload = {"cwd": str(root), "session_id": sid, **payload}
    monkeypatch.setattr(hook, "read_stdin",
                        lambda timeout=5.0: json.dumps(payload))
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(Args())
    return out.getvalue()


def edit(root, monkeypatch, path, sid="s1"):
    return hook_event(root, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(path)}}, sid)


def baseline(root, monkeypatch):
    """The session's first hook event: an edit of a SQL file."""
    edit(root, monkeypatch, root / "models" / "q.sql")
    return session(root)["user_config_base"]


def stop(root, monkeypatch, sid="s1"):
    """What the agent is told at the end of the turn (decoded from the
    hook's JSON, so Windows paths compare as printed), or ""."""
    out = hook_event(root, monkeypatch, {"hook_event_name": "Stop",
                                         "stop_hook_active": False}, sid)
    if not out.strip():
        return ""
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def session(root):
    return json.loads((root / ".truequery" / "session.json").read_text())


def review(root, monkeypatch, *extra):
    return run_cli(["review", "models/q.sql", *extra], monkeypatch, root)


def verify(root, monkeypatch):
    return run_cli(["verify", "--query", "models/q.sql"], monkeypatch, root)


def changed_lines(out):
    return [ln for ln in out.splitlines()
            if ln.startswith("Changed      your config")]


# -- a change during the session is named ------------------------------------------
def test_allow_write_role_added_is_named(shop, monkeypatch):
    write_config({"rules": {}})
    base = baseline(shop, monkeypatch)
    assert base["state"] == "ok" and set(base["keys"]) == {"rules"}
    write_config({"rules": {}, "allow_write_role": {str(shop): ["lite"]}})
    want = (f"Changed      your config ({label()}) changed {SINCE}: "
            f"allow_write_role (added). {TAIL}")
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [want]
    _, out, _ = verify(shop, monkeypatch)
    assert changed_lines(out) == [want]


def test_facts_values_changed_is_named(shop, monkeypatch):
    """An agent that turns on the keeping of values is seen."""
    others = {f"a{i}": i for i in range(12)}
    write_config({"facts_values": False})
    baseline(shop, monkeypatch)
    write_config({"facts_values": True, **others})
    _, out, _ = review(shop, monkeypatch)
    (line,) = changed_lines(out)
    assert f"changed {SINCE}: facts_values, a0 (added)" in line


def test_mysql_functions_changed_is_named(shop, monkeypatch):
    write_config({"mysql_functions": ["my_fn"], "rules": {}})
    baseline(shop, monkeypatch)
    write_config({"mysql_functions": ["my_fn", "other_fn"], "rules": {}})
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) changed {SINCE}: "
        f"mysql_functions. {TAIL}"]


def test_rules_changed_and_several_settings(shop, monkeypatch):
    write_config({"rules": {"sql/select-star": {"enabled": True}},
                  "interrupt_edits": True})
    baseline(shop, monkeypatch)
    write_config({"rules": {"sql/select-star": {"enabled": False}},
                  "mysql_functions": ["x"]})
    _, out, _ = verify(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) changed {SINCE}: "
        f"interrupt_edits (removed), mysql_functions (added), rules. {TAILS}"]


def test_the_same_setting_written_another_way_is_not_a_setting_change(
        shop, monkeypatch):
    write_config({"mysql_functions": ["a_fn", "b_fn"],
                  "allow_write_role": {str(shop): ["x", "y"]}})
    baseline(shop, monkeypatch)
    write_config({"mysql_functions": ["B_FN", "a_fn"],
                  "allow_write_role": {str(shop) + "/": ["y", "x"]}})
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) was edited {SINCE}, but no "
        f"setting in it changed. {TAIL}"]


# -- created, deleted, unreadable, invalid -------------------------------------------
def test_created(shop, monkeypatch):
    assert baseline(shop, monkeypatch)["state"] == "absent"
    write_config({"allow_write_role": {str(shop): ["lite"]}})
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) was created {SINCE}; it sets: "
        f"allow_write_role. {TAIL}"]


def test_deleted(shop, monkeypatch):
    write_config({"rules": {}, "hook_result_checks": True})
    baseline(shop, monkeypatch)
    config_path().unlink()
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) was deleted {SINCE} (it set: "
        f"hook_result_checks, rules). {TAIL}"]


def test_replaced_by_a_folder_is_unreadable(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    config_path().unlink()
    config_path().mkdir()
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) changed {SINCE} and can't be "
        f"read now. {TAIL}"]


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid")
                                         and os.geteuid() == 0),
                    reason="file modes don't stop root or Windows")
def test_unreadable(shop, monkeypatch):
    path = write_config({"rules": {}})
    baseline(shop, monkeypatch)
    path.chmod(0)
    try:
        change = hook.session_user_config_change(str(shop))
        assert change["how"] == "unreadable"
        line = RP.user_config_line(change)
        assert line.endswith(f"changed {SINCE} and can't be read now. {TAIL}")
    finally:
        path.chmod(0o600)


def test_invalid_yaml(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config("rules: [unclosed\n")
    # review and verify --query stop on a broken user config with its own
    # error (as before), so they print no receipt ...
    for run in (review, verify):
        code, out, err = run(shop, monkeypatch)
        assert code == 2 and "not valid YAML" in err and "Changed" not in out
    # ... and the end of the turn says both.
    out = stop(shop, monkeypatch)
    assert "not valid YAML" in out
    assert (f"the user's TrueQuery config ({label()}) changed since this session "
            "started and isn't a valid config now, so its settings can't be "
            "named.") in out
    change = hook.session_user_config_change(str(shop))
    assert RP.user_config_line(change) == (
        f"Changed      your config ({label()}) changed {SINCE} and isn't a "
        f"valid config now, so its settings can't be named. {TAIL}")


def test_not_a_mapping_and_not_utf8_are_invalid(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config("- a\n- b\n")
    assert hook.session_user_config_change(str(shop))["how"] == "invalid"
    config_path().write_bytes(b"rules: \xff\xfe\n")
    assert hook.session_user_config_change(str(shop))["how"] == "invalid"


def test_created_invalid_and_large(shop, monkeypatch):
    baseline(shop, monkeypatch)
    write_config("{{{")
    change = hook.session_user_config_change(str(shop))
    assert RP.user_config_text(change) == (
        f"your config ({label()}) was created {SINCE} and isn't a valid config "
        "now, so its settings can't be named.")
    config_path().write_bytes(b"# x\n" * (S.USER_CONFIG_MAX_BYTES // 4 + 1))
    change = hook.session_user_config_change(str(shop))
    assert RP.user_config_text(change) == (
        f"your config ({label()}) was created {SINCE}; it's over 1 MiB, so its "
        "settings aren't named.")


def test_readable_again_names_what_it_sets(shop, monkeypatch):
    write_config("{{{")
    baseline(shop, monkeypatch)
    write_config({"allow_write_role": {}, "rules": {}})
    change = hook.session_user_config_change(str(shop))
    assert RP.user_config_text(change) == (
        f"your config ({label()}) changed {SINCE}; it couldn't be read before, "
        "and now sets: allow_write_role, rules.")


# -- nothing to say ----------------------------------------------------------------
def test_no_change_no_line(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    _, out, _ = review(shop, monkeypatch)
    assert "Changed " not in out
    assert "your config" not in stop(shop, monkeypatch)


def test_absent_throughout_no_line(shop, monkeypatch):
    baseline(shop, monkeypatch)
    _, out, _ = verify(shop, monkeypatch)
    assert "Changed " not in out


def test_edited_then_restored_to_the_same_bytes_no_line(shop, monkeypatch):
    path = write_config({"rules": {}})
    before = path.read_bytes()
    baseline(shop, monkeypatch)
    write_config({"rules": {}, "allow_write_role": {str(shop): ["lite"]}})
    path.write_bytes(before)
    _, out, _ = review(shop, monkeypatch)
    assert "Changed " not in out


def test_no_baseline_no_line(shop, monkeypatch):
    write_config({"rules": {}})
    write_config({"allow_write_role": {str(shop): ["lite"]}})
    assert "your config" not in review(shop, monkeypatch)[1]


def test_no_baseline_no_line_even_with_a_session_file(shop, monkeypatch):
    """A session.json written by verify --query (no hook) has no baseline."""
    verify(shop, monkeypatch)
    assert session(shop)["user_config_base"] is None
    write_config({"rules": {}})
    _, out, _ = verify(shop, monkeypatch)
    assert "your config" not in out


def test_a_damaged_record_is_said_not_dropped(shop, monkeypatch):
    baseline(shop, monkeypatch)
    data = session(shop)
    data["user_config_base"] = {"state": "ok", "sha256": 7, "keys": []}
    (shop / ".truequery" / "session.json").write_text(json.dumps(data))
    want = (f"Changed      your config ({label()}) can't be compared: the record "
            "of it kept when the agent session started (in "
            ".truequery/session.json) was changed or is damaged. Check that "
            "it holds only settings you made.")
    assert changed_lines(review(shop, monkeypatch)[1]) == [want]
    # the hook keeps it (never re-recorded over) and says it once
    out = stop(shop, monkeypatch)
    assert "can't be compared" in out and "Tell the user" in out
    assert session(shop)["user_config_base"]["state"] == "broken"
    assert "can't be compared" not in stop(shop, monkeypatch)


def test_a_new_session_takes_a_new_baseline(shop, monkeypatch):
    baseline(shop, monkeypatch)
    write_config({"rules": {}})
    edit(shop, monkeypatch, shop / "models" / "q.sql", sid="s2")
    assert "Changed " not in review(shop, monkeypatch)[1]


# -- XDG_CONFIG_HOME ---------------------------------------------------------------
def test_xdg_config_home_is_respected(shop, monkeypatch, tmp_path):
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    baseline(shop, monkeypatch)
    # The default place isn't the config any more: a change there is quiet.
    home_cfg = Path(os.environ["HOME"]) / ".config" / "truequery" / "config.yaml"
    home_cfg.parent.mkdir(parents=True, exist_ok=True)
    home_cfg.write_text("rules: {}\n", encoding="utf-8")
    assert "your config" not in review(shop, monkeypatch)[1]
    write_config({"rules": {}})          # under $XDG_CONFIG_HOME
    _, out, _ = review(shop, monkeypatch)
    assert label() == str(xdg / "truequery" / "config.yaml")
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) was created {SINCE}; it sets: "
        f"rules. {TAIL}"]


# -- never a value -----------------------------------------------------------------
def test_values_are_never_printed_or_kept(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config({"rules": {"sql/select-star": {"enabled": False}},
                  "allow_write_role": {SECRET_FOLDER: ["lite"]},
                  "mysql_functions": [SECRET_FN]})
    outs = [review(shop, monkeypatch)[1],
            review(shop, monkeypatch, "--json")[1],
            verify(shop, monkeypatch)[1],
            stop(shop, monkeypatch),
            (shop / ".truequery" / "session.json").read_text()]
    for out in outs:
        for value in (SECRET_FOLDER, "secret-folder", SECRET_FN,
                      "select-star", "lite]"):
            assert value not in out, (value, out)
    assert "allow_write_role" in outs[0] and "mysql_functions" in outs[0]


def test_odd_setting_names_are_counted_not_shown(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config({"rules": {}, "a\nChanged      fake": 1, "x" * 200: 2})
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) changed {SINCE}: 2 other "
        f"settings. {TAILS}"]
    assert "fake" not in out and "x" * 65 not in out


def test_review_json_names_settings_only(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config({"rules": {}, "allow_write_role": {SECRET_FOLDER: ["lite"]}})
    _, out, _ = review(shop, monkeypatch, "--json")
    doc = json.loads(out)
    assert doc["receipt"]["user_config_changed"] == {
        "how": "changed", "settings": [["allow_write_role", "added"]],
        "sets": []}


# -- the hook ----------------------------------------------------------------------
def test_stop_names_it_once(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config({"rules": {}, "allow_write_role": {str(shop): ["lite"]}})
    text = stop(shop, monkeypatch)
    assert (f"[TrueQuery] the user's TrueQuery config ({label()}) changed since "
            "this session started: allow_write_role (added). Tell the user and "
            "ask them to confirm they made this change; never change their "
            "config yourself.") in text
    assert "user's TrueQuery config" not in stop(shop, monkeypatch)  # once
    write_config({"rules": {}, "mysql_functions": ["f"]})  # another change
    assert "changed since this session started: mysql_functions (added)." \
        in stop(shop, monkeypatch)
    write_config({"rules": {}})   # back to the baseline's bytes: quiet
    assert "user's TrueQuery config" not in stop(shop, monkeypatch)


def test_stop_without_data_work_still_names_it(tmp_path, monkeypatch):
    root = tmp_path / "plain"
    root.mkdir()
    assert stop(root, monkeypatch) == ""      # the baseline: config absent
    write_config({"hook_result_checks": False})
    out = stop(root, monkeypatch)
    assert "the user's TrueQuery config" in out
    assert "was created since this session started; it sets: " \
        "hook_result_checks." in out


def test_an_edit_of_the_config_at_the_first_event_counts(shop, monkeypatch):
    path = write_config({"allow_write_role": {str(shop): ["lite"]}})
    edit(shop, monkeypatch, path)                # wakes the hook
    assert session(shop)["user_config_base"]["edited"] is True
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({label()}) was edited {SINCE}, before "
        "TrueQuery first looked at it, so which settings changed isn't "
        f"known; it sets: allow_write_role. {TAIL}"]


def test_a_shell_write_to_the_config_at_the_first_event_counts(shop,
                                                              monkeypatch):
    write_config({"rules": {}})
    hook_event(shop, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "echo 'mysql_functions: [f]' >> "
                                  "~/.config/truequery/config.yaml"}})
    assert session(shop)["user_config_base"]["edited"] is True


def test_an_edit_elsewhere_is_not_the_config(shop, monkeypatch):
    other = shop / "config.yaml"
    other.write_text("rules: {}\n")
    assert not hook.is_user_config_path(str(other), str(shop))
    assert hook.is_user_config_path("~/.config/truequery/config.yaml",
                                    str(shop))


def test_a_linked_config_is_followed(shop, monkeypatch, tmp_path):
    real = tmp_path / "real.yaml"
    real.write_text("rules: {}\n")
    config_path().parent.mkdir(parents=True, exist_ok=True)
    try:
        config_path().symlink_to(real)
    except OSError:
        pytest.skip("no symlinks here")
    baseline(shop, monkeypatch)
    real.write_text("rules: {}\nallow_write_role: {}\n")
    change = hook.session_user_config_change(str(shop))
    assert change["settings"] == [("allow_write_role", "added")]
    assert hook.is_user_config_path(str(real), str(shop))


# -- exit codes don't change -------------------------------------------------------
def test_exit_codes_unchanged(shop, monkeypatch):
    baseline(shop, monkeypatch)
    code_before, _, _ = verify(shop, monkeypatch)
    review_before, _, _ = review(shop, monkeypatch)
    write_config({"rules": {}, "mysql_functions": ["f"]})
    code_after, out, _ = verify(shop, monkeypatch)
    review_after, out2, _ = review(shop, monkeypatch)
    assert changed_lines(out) and changed_lines(out2)
    assert (code_before, review_before) == (code_after, review_after)


# -- MCP ---------------------------------------------------------------------------
def mcp_call(root, name, arguments):
    from truequery import mcp_server
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": name, "arguments": arguments}})
    return resp["result"]["content"][0]["text"]


def test_mcp_first_line_includes_it(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config({"rules": {}, "allow_write_role": {str(shop): ["lite"]}})
    want = ("; the user's TrueQuery config changed (see Changed below): "
            "tell the user")
    for name, args in (("truequery_verify_query", {"path": "models/q.sql"}),
                       ("truequery_review", {"paths": ["models/q.sql"]})):
        text = mcp_call(shop, name, args)
        first = text.splitlines()[0]
        assert want in first, (name, first)
        assert "contracts, metrics or ignores changed" not in first
        assert "Changed      your config" in text


def test_mcp_first_line_quiet_without_a_change(shop, monkeypatch):
    baseline(shop, monkeypatch)
    text = mcp_call(shop, "truequery_verify_query", {"path": "models/q.sql"})
    assert "TrueQuery config" not in text


# -- the comparison itself ---------------------------------------------------------
def test_changes_between_states():
    absent = {"state": "absent", "sha256": None, "keys": {}}
    ok = {"state": "ok", "sha256": "a", "keys": {"rules": "1"}}
    assert S.user_config_changes(absent, absent) is None
    assert S.user_config_changes(ok, ok) is None
    assert S.user_config_changes(None, ok) is None
    assert S.user_config_changes(ok, absent)["how"] == "deleted"
    big = {"state": "large", "sha256": "b", "keys": {}}
    assert S.user_config_changes(ok, big)["how"] == "large"
    assert S.user_config_changes(big, {**big, "sha256": "c"})["how"] == "large"
    unread = {"state": "unreadable", "sha256": None, "keys": {}}
    assert S.user_config_changes(unread, unread) is None
    assert S.user_config_changes(unread, ok)["how"] == "unknown_before"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
def test_a_pipe_in_place_of_the_config_never_blocks(shop, monkeypatch):
    """Opening a named pipe blocks until a writer comes: neither the
    fingerprint nor the settings read open anything but a regular file."""
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    config_path().unlink()
    os.mkfifo(config_path())
    assert S.user_config_state()["state"] == "unreadable"
    assert S._load_yaml(str(config_path())) == {}
    S.effective(project={})
    assert "can't be read now" in stop(shop, monkeypatch)


# -- review round 1 ------------------------------------------------------------------
LAUGHS = "\n".join(
    ["a: &a [x, x, x, x, x, x, x, x, x, x]"]
    + [f"{chr(98 + i)}: &{chr(98 + i)} [" + ", ".join([f"*{chr(97 + i)}"] * 10)
       + "]" for i in range(8)]) + "\n"


def test_aliases_are_hashed_once_not_expanded(shop, monkeypatch):
    """A 9-level "billion laughs" file (10^9 leaves through aliases) is
    fingerprinted in a blink, and a change inside it is still seen."""
    import time
    write_config(LAUGHS)
    started = time.monotonic()
    base = baseline(shop, monkeypatch)
    assert time.monotonic() - started < 2
    assert base["state"] == "ok" and set(base["keys"]) == set("abcdefghi")
    write_config(LAUGHS.replace("[x, x, x", "[y, x, x"))
    change = hook.session_user_config_change(str(shop))
    assert [n for n, _ in change["settings"]] == list("abcdefghi")


def test_a_value_past_the_budget_is_tied_to_the_file(monkeypatch):
    monkeypatch.setattr(S, "_DIGEST_BUDGET", 5)
    write_config({"rules": {str(i): i for i in range(20)}, "version": 1})
    one = S.user_config_state()
    assert one["keys"]["rules"].startswith("opaque:")
    write_config({"rules": {str(i): i for i in range(20)}, "version": 2})
    two = S.user_config_state()
    assert [n for n, _ in S.user_config_changes(one, two)["settings"]] == [
        "rules", "version"]


def test_known_settings_are_never_folded(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config({"rules": {}, "allow_write_role": {},
                  **{f"aa{i}": i for i in range(12)}})
    line = changed_lines(review(shop, monkeypatch)[1])[0]
    assert ": allow_write_role (added), aa0 (added)," in line
    assert "aa7 (added) and 2 other settings." in line   # aa10, aa11 sort early


def test_a_set_value_hashes_the_same_in_every_process(tmp_path):
    import subprocess
    import sys
    write_config("rules: !!set {b, a, c, d, e, f}\n")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from truequery import settings as S; "
            "print(S.user_config_state()['keys']['rules'])")
    src = str(Path(S.__file__).parent.parent)
    seen = {subprocess.run([sys.executable, "-c", code, src], env={
        **os.environ, "PYTHONHASHSEED": seed}, capture_output=True,
        text=True, check=True).stdout for seed in ("1", "2", "3")}
    assert len(seen) == 1


def test_another_config_place_is_not_compared(shop, monkeypatch, tmp_path):
    """A receipt read with another XDG_CONFIG_HOME (or HOME) than the
    hook's names nothing rather than a false created or deleted."""
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "elsewhere"))
    assert hook.session_user_config_change(str(shop)) is None
    assert "your config" not in review(shop, monkeypatch)[1]


def test_odd_names_never_reach_json_or_session(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    write_config({"rules": {}, SECRET_FOLDER: ["lite"],
                  "evil\nChanged      fake": 1})
    stop(shop, monkeypatch)
    _, out, _ = review(shop, monkeypatch, "--json")
    doc = json.loads(out)["receipt"]["user_config_changed"]
    names = [n for n, _ in doc["settings"]]
    assert len(names) == 2 and all(n.startswith("other:") for n in names)
    for text in (out, (shop / ".truequery" / "session.json").read_text()):
        assert "secret-folder" not in text and "evil" not in text


def test_a_large_file_is_read_only_up_to_the_limit(monkeypatch):
    path = write_config("rules: {}\n")
    with open(path, "ab") as handle:
        handle.write(b"#" * (S.USER_CONFIG_MAX_BYTES + 10))
    reads = []
    real = S._open_regular

    def spy(p):
        handle = real(p)
        orig = handle.read
        handle.read = lambda n=-1: reads.append(n) or orig(n)
        return handle
    monkeypatch.setattr(S, "_open_regular", spy)
    one = S.user_config_state()
    assert one["state"] == "large" and reads == [S.USER_CONFIG_MAX_BYTES + 1]
    with open(path, "ab") as handle:
        handle.write(b"#")
    assert S.user_config_changes(one, S.user_config_state())["how"] == "large"


def test_mcp_one_clause_with_both_changed_lines(shop, monkeypatch):
    from truequery import mcp_server
    out = ("Checked      x\nChanged      during the last agent session: "
           "contracts/a.yaml (declarations and waivers: confirm with the "
           "owner)\nChanged      your config (~/x) changed since the last "
           "agent session started: rules. Check that you made this change "
           "yourself.\n")
    assert mcp_server._changed_warning(out) == (
        "; contracts, metrics or ignores and the user's TrueQuery config "
        "changed (see Changed below): tell the user")
    assert mcp_server._changed_warning("Checked      x\n") == ""


# -- the baseline when the session starts -------------------------------------------
def session_start(root, monkeypatch, sid="s1"):
    return hook_event(root, monkeypatch, {"hook_event_name": "SessionStart",
                                          "source": "startup"}, sid)


def test_session_start_takes_the_baseline_and_says_nothing(shop, monkeypatch):
    write_config({"rules": {}})
    assert session_start(shop, monkeypatch) == ""
    assert session(shop)["user_config_base"]["keys"].keys() == {"rules"}
    assert isinstance(session(shop)["declared_base"], dict)
    # a config edit by a shell command the hook never sees as a write
    write_config({"rules": {}, "allow_write_role": {str(shop): ["lite"]}})
    out = stop(shop, monkeypatch)
    assert "changed since this session started: allow_write_role (added)." \
        in out


def test_session_start_on_resume_keeps_the_baseline(shop, monkeypatch):
    write_config({"rules": {}})
    session_start(shop, monkeypatch)
    write_config({"rules": {}, "mysql_functions": ["f"]})
    session_start(shop, monkeypatch)         # resume or compact: same id
    assert "mysql_functions (added)" in changed_lines(
        review(shop, monkeypatch)[1])[0]


def test_the_plugin_registers_session_start():
    root = Path(__file__).resolve().parents[1]
    hooks = json.loads((root / "plugin" / "hooks" / "hooks.json").read_text())
    assert set(hooks["hooks"]) == {"SessionStart", "PostToolUse", "Stop"}
    assert "matcher" not in hooks["hooks"]["SessionStart"][0]


def test_a_shell_write_through_home_counts(shop, monkeypatch):
    write_config({"rules": {}})
    hook_event(shop, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": 'printf "x: 1\\n" >> '
                                  '"$HOME/.config/truequery/config.yaml"'}})
    assert session(shop)["user_config_base"]["edited"] is True
    assert hook.is_user_config_path(
        "${XDG_CONFIG_HOME}/truequery/config.yaml", str(shop))


def test_a_big_setting_leaves_the_others_their_own_hash(monkeypatch):
    monkeypatch.setattr(S, "_DIGEST_BUDGET", 50)
    write_config({"junk": list(range(200)), "allow_write_role": {"/a": ["x"]}})
    one = S.user_config_state()
    assert one["keys"]["junk"].startswith("opaque:")
    assert not one["keys"]["allow_write_role"].startswith("opaque:")
    write_config({"junk": list(range(201)), "allow_write_role": {"/a": ["x"]}})
    change = S.user_config_changes(one, S.user_config_state())
    assert change["settings"] == [("junk", "changed")]
