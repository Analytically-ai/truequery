"""`truequery install` writes a hook command into the agent's config.

- A `truequery` in uv's cache (uvx, `uv run --with`) may be removed by
  `uv cache prune` or `uv cache clean`, so its path isn't written: the hook
  becomes `uvx --from truequery==<version> truequery hook --harness <h>`,
  which uv starts again whenever it's needed.
- Through the plugin's launcher, install writes nothing and says what to
  run instead.
- Any other install writes the path of the running `truequery`, as before.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

import truequery.hook as hook
from truequery import __version__

UVX = f"uvx --quiet --from truequery=={__version__} truequery hook --harness codex"
EXE = "truequery.exe" if sys.platform == "win32" else "truequery"


class Args:
    def __init__(self, harness="codex", scope="project"):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, scope)


def _exe(folder):
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / EXE
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _no_config_written(root):
    return not any((root / d).exists() for d in (".codex", ".claude", ".muse"))


def _commands(root):
    data = json.loads((root / ".codex" / "hooks.json").read_text("utf-8"))
    return {h["command"] for groups in data.get("hooks", {}).values()
            for g in groups for h in g["hooks"]}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("TRUEQUERY_LAUNCHER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    root = tmp_path / "p"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def _running(monkeypatch, env_dir, argv0=None):
    """As if this Python were the one in `env_dir`."""
    monkeypatch.setattr(hook.sys, "prefix", str(env_dir))
    monkeypatch.setattr(hook.sys, "argv", [str(argv0 or env_dir / "bin" / EXE),
                                           "install"])


@pytest.mark.parametrize("harness", ["codex", "claude", "muse"])
def test_install_refuses_from_the_plugin_launcher(tmp_path, monkeypatch,
                                                  capsys, project, harness):
    env = tmp_path / "uvcache" / "builds-v0" / ".tmpAbC"
    _exe(env / "bin")
    _running(monkeypatch, env)
    monkeypatch.setenv("TRUEQUERY_LAUNCHER", "plugin")
    assert hook.install(Args(harness)) == 2
    err = capsys.readouterr().err
    assert "temporary" in err and "Nothing was changed" in err
    assert f"`uv tool install truequery=={__version__}`" in err
    assert f"`pip install truequery=={__version__}`" in err
    assert f"`truequery install --harness {harness}`" in err
    assert (f"`uvx --from truequery=={__version__} truequery install "
            f"--harness {harness}`") in err
    assert _no_config_written(project)


@pytest.mark.parametrize("cache", ["archive-v0", "builds-v0"])
def test_install_from_uvs_cache_writes_the_uvx_command(tmp_path, monkeypatch,
                                                      capsys, project, cache):
    env = tmp_path / "uvcache" / cache / "aPSH0GHZ"
    _exe(env / "bin")
    _running(monkeypatch, env)
    assert hook.install(Args("codex")) == 0
    assert _commands(project) == {UVX}
    assert f"hook command is {UVX}" in capsys.readouterr().out


def test_python_m_inside_uv_run_writes_the_uvx_command(tmp_path, monkeypatch,
                                                       project):
    """`uv run --with truequery python -m truequery.cli install`: argv[0]
    is the module's file, and `which truequery` finds the temporary bin/."""
    env = tmp_path / "uvcache" / "builds-v0" / ".tmp6TE1lE"
    bindir = env / "bin"
    _exe(bindir)
    module = env / "lib" / "site-packages" / "truequery" / "cli.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    _running(monkeypatch, env, argv0=module)
    monkeypatch.setenv("PATH", str(bindir))
    assert hook.install(Args("codex")) == 0
    assert _commands(project) == {UVX}


def test_a_uv_cache_copy_found_on_path_isnt_written(tmp_path, monkeypatch,
                                                    project):
    """Running from a lasting Python whose `truequery` on PATH is in uv's
    cache: the path `which` finds decides, not only argv[0]."""
    _exe(tmp_path / "venv" / "bin")
    bindir = tmp_path / "uvcache" / "archive-v0" / "xyz" / "bin"
    _exe(bindir)
    monkeypatch.setattr(hook.sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(hook.sys, "argv", ["truequery", "install"])
    monkeypatch.setenv("PATH", str(bindir))
    assert hook.install(Args("codex")) == 0
    assert _commands(project) == {UVX}


def test_install_still_writes_a_lasting_path(tmp_path, monkeypatch, project):
    env = tmp_path / "venv"
    exe = _exe(env / "bin")
    _running(monkeypatch, env)
    assert hook.install(Args("codex")) == 0
    (command,) = _commands(project)
    assert command.startswith(str(exe)) or command.startswith(f'"{exe}"')
    assert command.endswith(" hook --harness codex")


def test_the_uvx_command_is_ours_for_status_and_uninstall(tmp_path,
                                                          monkeypatch,
                                                          capsys, project):
    env = tmp_path / "uvcache" / "archive-v0" / "aPSH0GHZ"
    _exe(env / "bin")
    _running(monkeypatch, env)
    assert hook.install(Args("codex")) == 0
    assert hook.scan(Args("codex"))["codex"][0] == "tq-install"
    assert hook.uninstall(Args("codex")) == 0
    assert "removed 2 hook entries" in capsys.readouterr().out
    assert _commands(project) == set()


def test_the_plugin_itself_is_still_named_first(tmp_path, monkeypatch,
                                                capsys, project):
    """With the plugin enabled, `install` for Claude Code says its hooks are
    already active, as before, and writes nothing."""
    env = tmp_path / "uvcache" / "builds-v0" / ".tmpAbC"
    _exe(env / "bin")
    _running(monkeypatch, env)
    monkeypatch.setenv("TRUEQUERY_LAUNCHER", "plugin")
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.json").write_text(
        '{"enabledPlugins": {"truequery@analytically": true}}', "utf-8")
    assert hook.install(Args("claude")) == 0
    assert "already active" in capsys.readouterr().out
    assert os.listdir(project / ".claude") == ["settings.json"]
