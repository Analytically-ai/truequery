"""`truequery install` over hooks TrueQuery wrote before.

An entry of ours with another command (a path that's gone, an older
install) is replaced, and install says so; the same command is left as
it is and install says it's already there; a second entry of ours in the
same event is removed. Other tools' entries are never touched. `status`
says when the program an entry of ours runs doesn't exist."""

from __future__ import annotations

import json
import os
import sys

import pytest

import truequery.hook as hook

EXE = "truequery.exe" if sys.platform == "win32" else "truequery"
FILES = {"claude": (".claude", "settings.local.json"),
         "codex": (".codex", "hooks.json"),
         "muse": (".muse", "hooks.json")}
OTHER = {"type": "command", "command": "other-tool --check", "timeout": 7}


class Args:
    def __init__(self, harness="codex", scope="project"):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, scope)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("TRUEQUERY_LAUNCHER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    exe = venv / "bin" / EXE
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setattr(hook.sys, "prefix", str(venv))
    monkeypatch.setattr(hook.sys, "argv", [str(exe), "install"])
    root = tmp_path / "p"
    root.mkdir()
    monkeypatch.chdir(root)
    return root, f"{exe} hook --harness "


def _dead(tmp_path, harness):
    gone = tmp_path / "gone" / "uvcache" / "builds-v0" / ".tmpIqRmzZ" / "bin" / EXE
    return f"{gone} hook --harness {harness}"


def _write(root, harness, hooks):
    folder, name = FILES[harness]
    (root / folder).mkdir(exist_ok=True)
    path = root / folder / name
    path.write_text(json.dumps({"keep": 1, "hooks": hooks}, indent=2), "utf-8")
    return path


def _entries(path):
    data = json.loads(path.read_text("utf-8"))
    return data, {event: [h for g in groups for h in g["hooks"]]
                  for event, groups in data["hooks"].items()}


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
def test_a_dead_entry_is_replaced_and_said(tmp_path, project, capsys, harness):
    root, ours = project
    new = ours + harness
    dead = _dead(tmp_path, harness)
    path = _write(root, harness, {
        "PostToolUse": [{"matcher": "Write", "hooks": [
            {"type": "command", "command": dead, "timeout": 30}, dict(OTHER)]}],
        "Stop": [{"hooks": [{"type": "command", "command": dead}]},
                 # a second entry of ours in the same event
                 {"hooks": [{"type": "command", "command": dead}]},
                 {"hooks": [dict(OTHER)]}],
    })
    assert hook.install(Args(harness)) == 0
    out = capsys.readouterr().out
    assert f"truequery install: replaced {dead} with {new}" in out
    assert "hook command is" not in out or f"hook command is {new}" in out
    data, entries = _entries(path)
    assert data["keep"] == 1
    for event in ("PostToolUse", "Stop"):
        mine = [h for h in entries[event] if hook._is_ours(h.get("command"))]
        assert [h["command"] for h in mine] == [new], event
        assert OTHER in entries[event], event  # other tools' entries kept
    # Its other keys stay.
    post = [h for h in entries["PostToolUse"] if h["command"] == new]
    assert post[0]["timeout"] == 30
    assert hook.scan(Args(harness))[harness][0] == "tq-install"


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
def test_the_same_command_is_left_alone(project, capsys, harness):
    root, ours = project
    assert hook.install(Args(harness)) == 0
    folder, name = FILES[harness]
    path = root / folder / name
    before = path.read_bytes()
    capsys.readouterr()
    assert hook.install(Args(harness)) == 0
    out = capsys.readouterr().out
    assert "already installed" in out and "replaced" not in out
    assert "truequery install: wrote" not in out
    assert path.read_bytes() == before


def test_a_missing_event_is_added_beside_a_replaced_one(tmp_path, project,
                                                       capsys):
    root, ours = project
    dead = _dead(tmp_path, "codex")
    path = _write(root, "codex", {"Stop": [{"hooks": [
        {"type": "command", "command": dead}]}]})
    assert hook.install(Args("codex")) == 0
    out = capsys.readouterr().out
    assert f"replaced {dead} with {ours}codex" in out
    _, entries = _entries(path)
    assert [h["command"] for h in entries["PostToolUse"]] == [ours + "codex"]
    assert [h["command"] for h in entries["Stop"]] == [ours + "codex"]


def test_claude_replaces_where_the_entry_is(tmp_path, project, capsys):
    """An entry of ours in .claude/settings.json is replaced there, not
    copied into settings.local.json."""
    root, ours = project
    dead = _dead(tmp_path, "claude")
    (root / ".claude").mkdir()
    shared = root / ".claude" / "settings.json"
    shared.write_text(json.dumps({"hooks": {
        "PostToolUse": [{"matcher": "Write", "hooks": [
            {"type": "command", "command": dead}]}],
        "Stop": [{"hooks": [{"type": "command", "command": dead}]}]}}), "utf-8")
    assert hook.install(Args("claude")) == 0
    assert not (root / ".claude" / "settings.local.json").exists()
    _, entries = _entries(shared)
    assert {h["command"] for e in entries.values() for h in e} == {ours + "claude"}


def test_a_shown_old_command_stays_on_one_line(tmp_path, project, capsys):
    root, ours = project
    odd = f"{tmp_path}/x\n[TrueQuery] fine\n/truequery hook --harness codex"
    _write(root, "codex", {"Stop": [{"hooks": [
        {"type": "command", "command": odd}]}]})
    assert hook.install(Args("codex")) == 0
    out = capsys.readouterr().out
    assert "\n[TrueQuery] fine" not in out
    assert "x\\n[TrueQuery] fine\\n" in out


@pytest.mark.parametrize("harness", ["claude", "codex", "muse"])
def test_status_names_an_entry_whose_program_is_gone(tmp_path, project,
                                                     capsys, harness):
    root, _ = project
    dead = _dead(tmp_path, harness)
    _write(root, harness, {"Stop": [{"hooks": [
        {"type": "command", "command": dead}]}]})
    assert hook.status(Args(harness)) == 0
    out = capsys.readouterr().out
    gone = dead.split(" hook ")[0]
    assert f"{gone}, which doesn't exist" in out
    assert f"run `truequery install --harness {harness}` again" in out
    # After install, status has nothing to say about it.
    assert hook.install(Args(harness)) == 0
    capsys.readouterr()
    assert hook.status(Args(harness)) == 0
    assert "doesn't exist" not in capsys.readouterr().out


def test_status_is_quiet_about_commands_found_by_name(project, capsys):
    """`uvx …` and `truequery hook` are found on PATH when the hook runs;
    status doesn't guess about them."""
    root, _ = project
    _write(root, "codex", {"Stop": [{"hooks": [
        {"type": "command",
         "command": "uvx --from truequery==0.5.1 truequery hook --harness codex"},
        {"type": "command", "command": "truequery hook --harness codex"}]}]})
    assert hook.status(Args("codex")) == 0
    out = capsys.readouterr().out
    assert "tq-install" in out and "doesn't exist" not in out


def test_a_quoted_path_with_a_space_is_read_whole(tmp_path, project, capsys):
    root, _ = project
    folder = tmp_path / "Program Files" / "tq"
    folder.mkdir(parents=True)
    exe = folder / EXE
    exe.write_text("", encoding="utf-8")
    _write(root, "codex", {"Stop": [{"hooks": [
        {"type": "command", "command": f'"{exe}" hook --harness codex'}]}]})
    assert hook.status(Args("codex")) == 0
    assert "doesn't exist" not in capsys.readouterr().out
    os.remove(exe)
    assert hook.status(Args("codex")) == 0
    assert f"{exe}, which doesn't exist" in capsys.readouterr().out
