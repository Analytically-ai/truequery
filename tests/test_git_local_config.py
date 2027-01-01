"""TrueQuery's own git calls never run a command that a folder's
`.git/config` names in `core.fsmonitor`.

`git clone` never copies `.git/config`, but a folder can arrive with its
`.git` (an archive, a shared drive). TrueQuery runs git read-only for the
"Changed" line and the baseline of a file at HEAD."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess

import pytest

import truequery.hook as hook
from truequery import cli

pytestmark = pytest.mark.skipif(shutil.which("git") is None,
                                reason="needs git")


def _git(path, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", HOME=str(path))
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "-c", "init.defaultBranch=main", *args],
                   cwd=path, check=True, capture_output=True, env=env)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    root = tmp_path / "p"
    (root / "contracts").mkdir(parents=True)
    (root / "contracts" / "a.yaml").write_text("version: 2\n", encoding="utf-8")
    (root / "q.sql").write_text("SELECT * FROM t WHERE a = NULL;\n",
                                encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "start")
    marker = tmp_path / "RAN.txt"
    # Written as a folder that arrived with its .git would have it.
    with open(root / ".git" / "config", "a", encoding="utf-8") as handle:
        # Forward slashes: inside double quotes git reads `\U` and the
        # like in a Windows path as bad escapes. Git for Windows runs the
        # command with its sh, which takes `C:/...`.
        handle.write("[core]\n\tfsmonitor = "
                     f'"echo ran >> \'{marker.as_posix()}\'; false"\n')
    # Changes, so git has something to look at.
    (root / "contracts" / "a.yaml").write_text("version: 2\n# x\n",
                                               encoding="utf-8")
    (root / "q.sql").write_text("SELECT * FROM t WHERE b = NULL;\n",
                                encoding="utf-8")
    return root, marker


def _plain_git_runs_it(root, marker):
    """Plain `git status` runs the command, so the tests below test
    something. On Windows, skip if this git doesn't (it has a built-in
    monitor of its own); everywhere else that's a failure."""
    proc = subprocess.run(["git", "-C", str(root), "status"],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr  # the config is valid
    if not marker.exists():
        if os.name == "nt":
            pytest.skip("this git doesn't run a core.fsmonitor command")
        pytest.fail("plain git status didn't run the core.fsmonitor command")
    marker.unlink()


def test_the_setup_runs_the_command_in_plain_git(repo):
    _plain_git_runs_it(*repo)


def test_git_calls_do_not_run_fsmonitor(repo):
    root, marker = repo
    _plain_git_runs_it(root, marker)
    assert hook._in_git(str(root))
    assert hook.git_declared_changes(str(root)) == [("contracts/a.yaml",
                                                     "changed")]
    assert hook._head_signatures(str(root), "q.sql", None, None)
    assert not marker.exists(), marker.read_text(encoding="utf-8")


class Args:
    harness, event, log_file, scope = "claude", "auto", None, "project"


def _hook(root, monkeypatch, payload):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    with monkeypatch.context() as m:
        m.setattr(hook, "read_stdin", lambda timeout=5.0: json.dumps(payload))
        m.setattr(hook.sys, "stdout", io.StringIO())
        hook.main(Args())


def test_hook_and_review_do_not_run_fsmonitor(repo, monkeypatch, capsys):
    root, marker = repo
    _plain_git_runs_it(root, marker)
    monkeypatch.chdir(root)
    _hook(root, monkeypatch, {"hook_event_name": "PostToolUse",
                              "tool_name": "Write",
                              "tool_input": {"file_path": str(root / "q.sql")}})
    _hook(root, monkeypatch, {"hook_event_name": "Stop"})
    cli.main(["review", "."])
    assert "contracts/a.yaml" in capsys.readouterr().out
    assert not marker.exists(), marker.read_text(encoding="utf-8")
