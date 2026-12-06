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
LABEL = "~/.config/truequery/config.yaml"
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
    return hook_event(root, monkeypatch, {"hook_event_name": "Stop",
                                          "stop_hook_active": False}, sid)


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
    want = (f"Changed      your config ({LABEL}) changed {SINCE}: "
            f"allow_write_role (added). {TAIL}")
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [want]
    _, out, _ = verify(shop, monkeypatch)
    assert changed_lines(out) == [want]


def test_mysql_functions_changed_is_named(shop, monkeypatch):
    write_config({"mysql_functions": ["my_fn"], "rules": {}})
    baseline(shop, monkeypatch)
    write_config({"mysql_functions": ["my_fn", "other_fn"], "rules": {}})
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({LABEL}) changed {SINCE}: "
        f"mysql_functions. {TAIL}"]


def test_rules_changed_and_several_settings(shop, monkeypatch):
    write_config({"rules": {"sql/select-star": {"enabled": True}},
                  "interrupt_edits": True})
    baseline(shop, monkeypatch)
    write_config({"rules": {"sql/select-star": {"enabled": False}},
                  "mysql_functions": ["x"]})
    _, out, _ = verify(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({LABEL}) changed {SINCE}: "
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
        f"Changed      your config ({LABEL}) was edited {SINCE}, but no "
        f"setting in it changed. {TAIL}"]


# -- created, deleted, unreadable, invalid -------------------------------------------
def test_created(shop, monkeypatch):
    assert baseline(shop, monkeypatch)["state"] == "absent"
    write_config({"allow_write_role": {str(shop): ["lite"]}})
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({LABEL}) was created {SINCE}; it sets: "
        f"allow_write_role. {TAIL}"]


def test_deleted(shop, monkeypatch):
    write_config({"rules": {}, "hook_result_checks": True})
    baseline(shop, monkeypatch)
    config_path().unlink()
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({LABEL}) was deleted {SINCE} (it set: "
        f"hook_result_checks, rules). {TAIL}"]


def test_replaced_by_a_folder_is_unreadable(shop, monkeypatch):
    write_config({"rules": {}})
    baseline(shop, monkeypatch)
    config_path().unlink()
    config_path().mkdir()
    _, out, _ = review(shop, monkeypatch)
    assert changed_lines(out) == [
        f"Changed      your config ({LABEL}) changed {SINCE} and can't be "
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
    code, out, err = review(shop, monkeypatch)
    lines = changed_lines(out + err)
    # review refuses a broken user config before its receipt; the change
    # itself is still worded on its own
    change = hook.session_user_config_change(str(shop))
    assert change["how"] == "invalid"
    assert RP.user_config_line(change) == (
        f"Changed      your config ({LABEL}) changed {SINCE} and isn't a "
        f"valid config now, so its settings can't be named. {TAIL}")
    assert lines in ([], [RP.user_config_line(change)])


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
        f"your config ({LABEL}) was created {SINCE} and isn't a valid config "
        "now, so its settings can't be named.")
    config_path().write_bytes(b"# x\n" * (S.USER_CONFIG_MAX_BYTES // 4 + 1))
    change = hook.session_user_config_change(str(shop))
    assert RP.user_config_text(change) == (
        f"your config ({LABEL}) was created {SINCE}; it's over 1 MiB, so its "
        "settings aren't named.")


def test_readable_again_names_what_it_sets(shop, monkeypatch):
    write_config("{{{")
    baseline(shop, monkeypatch)
    write_config({"allow_write_role": {}, "rules": {}})
    change = hook.session_user_config_change(str(shop))
    assert RP.user_config_text(change) == (
        f"your config ({LABEL}) changed {SINCE}; it couldn't be read before, "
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


def test_a_tampered_baseline_is_ignored(shop, monkeypatch):
    baseline(shop, monkeypatch)
    data = session(shop)
    data["user_config_base"] = {"state": "ok", "sha256": 7, "keys": []}
    (shop / ".truequery" / "session.json").write_text(json.dumps(data))
    write_config({"rules": {}})
    assert hook.session_user_config_change(str(shop)) is None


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
    label = S.user_config_label()
    assert label == str(xdg / "truequery" / "config.yaml")
    assert changed_lines(out) == [
        f"Changed      your config ({label}) was created {SINCE}; it sets: "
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
        f"Changed      your config ({LABEL}) changed {SINCE}: 2 other "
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
    out = stop(shop, monkeypatch)
    text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert (f"[TrueQuery] the user's TrueQuery config ({LABEL}) changed since "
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
        f"Changed      your config ({LABEL}) was edited {SINCE}, before "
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
