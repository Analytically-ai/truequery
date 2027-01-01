"""`truequery install` writes the path of the running `truequery` into the
agent's hook config. When that `truequery` lives in a temporary
environment (the plugin's launcher, `uv run --with`), the path is gone
after the command, so the hooks would never run: install refuses and says
what to run instead."""

from __future__ import annotations

import os
import sys

import pytest

import truequery.hook as hook
from truequery import __version__


class Args:
    def __init__(self, harness="codex", scope="project"):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, scope)


def _exe(folder):
    folder.mkdir(parents=True)
    exe = folder / ("truequery.exe" if sys.platform == "win32" else "truequery")
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _no_config_written(root):
    return not any((root / d).exists() for d in (".codex", ".claude", ".muse"))


@pytest.mark.parametrize("harness", ["codex", "claude", "muse"])
def test_install_refuses_from_the_plugin_launcher(tmp_path, monkeypatch,
                                                  capsys, harness):
    exe = _exe(tmp_path / "uvcache" / "builds-v0" / ".tmpAbC" / "bin")
    monkeypatch.setattr(hook.sys, "argv", [str(exe), "install"])
    monkeypatch.setenv("TRUEQUERY_LAUNCHER", "plugin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "p"
    root.mkdir()
    monkeypatch.chdir(root)
    assert hook.install(Args(harness)) == 2
    err = capsys.readouterr().err
    assert "temporary" in err and "Nothing was changed" in err
    assert f"uvx --from truequery=={__version__} truequery install " \
           f"--harness {harness}" in err
    assert f"pip install truequery=={__version__}" in err
    assert _no_config_written(root)


def test_install_refuses_from_a_uv_run_environment(tmp_path, monkeypatch,
                                                   capsys):
    exe = _exe(tmp_path / "uvcache" / "builds-v0" / ".tmpXyZ" / "bin")
    monkeypatch.setattr(hook.sys, "argv", [str(exe), "install"])
    monkeypatch.delenv("TRUEQUERY_LAUNCHER", raising=False)
    root = tmp_path / "p"
    root.mkdir()
    monkeypatch.chdir(root)
    assert hook.install(Args("codex")) == 2
    assert "temporary" in capsys.readouterr().err
    assert _no_config_written(root)


def test_install_still_writes_a_lasting_path(tmp_path, monkeypatch, capsys):
    exe = _exe(tmp_path / "venv" / "bin")
    monkeypatch.setattr(hook.sys, "argv", [str(exe), "install"])
    monkeypatch.delenv("TRUEQUERY_LAUNCHER", raising=False)
    root = tmp_path / "p"
    root.mkdir()
    monkeypatch.chdir(root)
    assert hook.install(Args("codex")) == 0
    assert (root / ".codex" / "hooks.json").is_file()
    assert str(exe) in (root / ".codex" / "hooks.json").read_text("utf-8")


def test_the_plugin_itself_is_still_named_first(tmp_path, monkeypatch,
                                                capsys):
    """With the plugin enabled, `install` for Claude Code says its hooks are
    already active, as before, and writes nothing."""
    exe = _exe(tmp_path / "uvcache" / "builds-v0" / ".tmpAbC" / "bin")
    monkeypatch.setattr(hook.sys, "argv", [str(exe), "install"])
    monkeypatch.setenv("TRUEQUERY_LAUNCHER", "plugin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "p"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text(
        '{"enabledPlugins": {"truequery@analytically": true}}', "utf-8")
    monkeypatch.chdir(root)
    assert hook.install(Args("claude")) == 0
    assert "already active" in capsys.readouterr().out
    assert not (root / ".claude" / "settings.local.json").exists()
    assert os.listdir(root / ".claude") == ["settings.json"]
