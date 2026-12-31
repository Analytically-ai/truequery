"""Plugin layout gates: one source tree, no-registry install hint."""
import json
import os

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
PLUGIN = os.path.join(ROOT, "plugin")


def test_shim_install_line_names_no_registry():
    with open(os.path.join(PLUGIN, "scripts", "tq-hook.sh"),
              encoding="utf-8") as handle:
        shim = handle.read()
    assert "uv tool install truequery" not in shim
    assert "pip install truequery" not in shim
    assert "CLAUDE_PLUGIN_ROOT" in shim


def test_marketplace_points_at_plugin_dir():
    with open(os.path.join(ROOT, ".claude-plugin", "marketplace.json"),
              encoding="utf-8") as handle:
        market = json.load(handle)
    sources = [p.get("source") for p in market["plugins"]]
    assert sources == ["./plugin"], sources


def test_plugin_is_self_contained():
    # The plugin manager copies only plugin/, so everything the plugin
    # runs (manifest, skill, hooks, shim, engine) must live inside it.
    for rel in (".claude-plugin/plugin.json", "skills/truequery/SKILL.md",
                "hooks/hooks.json", "scripts/tq-hook.sh", "bin/truequery",
                "bin/truequery.cmd",
                "engine/pyproject.toml", "engine/src/truequery/cli.py"):
        assert os.path.isfile(os.path.join(PLUGIN, rel)), rel


def test_versions_agree():
    import tomllib
    from truequery import __version__
    with open(os.path.join(PLUGIN, "engine", "pyproject.toml"), "rb") as handle:
        project = tomllib.load(handle)["project"]
    with open(os.path.join(PLUGIN, ".claude-plugin", "plugin.json"),
              encoding="utf-8") as handle:
        manifest = json.load(handle)
    assert project["version"] == __version__ == manifest["version"]


def test_shim_ignores_a_foreign_tq_and_never_fails(tmp_path):
    """Another tool's `tq` on PATH must never run as our hook, and the
    shim exits 0 whatever happens (exit 2 would block a Stop)."""
    import shutil
    import subprocess
    import sys
    if sys.platform == "win32" or shutil.which("sh") is None:
        return
    fake = tmp_path / "tq"
    fake.write_text("#!/bin/sh\necho foreign; exit 2\n", encoding="utf-8")
    fake.chmod(0o755)
    proc = subprocess.run(
        ["sh", os.path.join(PLUGIN, "scripts", "tq-hook.sh")],
        input="{}", capture_output=True, text=True, timeout=30,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path),
             "CLAUDE_PLUGIN_ROOT": PLUGIN})
    assert proc.returncode == 0
    assert "foreign" not in proc.stdout
    assert "docs.astral.sh/uv" in proc.stdout



def test_license_ships_with_the_plugin_and_the_engine():
    # The marketplace copies only plugin/, and wheels only plugin/engine/.
    for name in ("LICENSE", "NOTICE"):
        with open(os.path.join(ROOT, name), encoding="utf-8") as handle:
            original = handle.read()
        for where in (PLUGIN, os.path.join(PLUGIN, "engine")):
            with open(os.path.join(where, name), encoding="utf-8") as handle:
                assert handle.read() == original, (where, name)


def _shim(tmp_path, tools, event='{"hook_event_name": "Stop"}'):
    """Run the shim with only the given fake tools on PATH. Each fake
    records how it was called and what version the shim expected."""
    import subprocess
    import sys
    if sys.platform == "win32":
        return None
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in tools.items():
        exe = bindir / name
        exe.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        exe.chmod(0o755)
    proc = subprocess.run(
        ["sh", os.path.join(PLUGIN, "scripts", "tq-hook.sh")],
        input=event, capture_output=True, text=True,
        timeout=30, env={"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(bindir.parent),
                         "CLAUDE_PLUGIN_ROOT": PLUGIN})
    assert proc.returncode == 0
    return proc.stdout


def _plugin_version():
    with open(os.path.join(PLUGIN, ".claude-plugin", "plugin.json"),
              encoding="utf-8") as handle:
        return json.load(handle)["version"]


def _fake_truequery(version):
    return (f'[ "$1" = --version ] && {{ echo "truequery {version}"; exit 0; }}\n'
            'echo "PATH-ENGINE wants=$TRUEQUERY_PLUGIN_VERSION input=$(cat)"\n')


FAKE_UV = ('[ "$1 $2" = "python find" ] && { echo /opt/py/python3; exit 0; }\n'
           'case "$*" in *"import truequery"*) exit 0 ;; esac\n'
           'echo "UV $* input=$(cat)"\n')

OWN = (f'run --quiet --offline --project {PLUGIN} --no-project --python '
       f'/opt/py/python3 --with-editable {PLUGIN}/engine -- truequery')


def test_shim_prefers_the_plugins_own_engine_over_path(tmp_path):
    # Even a `truequery` on PATH that claims this version may be stale
    # code; the plugin's own engine (editable) is always current.
    out = _shim(tmp_path, {"truequery": _fake_truequery(_plugin_version()),
                           "uv": FAKE_UV})
    if out is not None:
        assert out.startswith(f"UV {OWN} hook --harness auto")
        assert "Stop" in out  # the event reached it


@pytest.mark.parametrize("tool,command,runs", [
    ("Bash", "ls -la", False),
    ("bash", "ls -la", False),
    ("Bash", "git status 2>&1", False),
    ("Bash", "make >/dev/null 2>&1", False),
    ("Bash", "echo hi >&2; pytest 2> err.log", False),
    ("Bash", "cat > q.sql <<'EOF'\nSELECT 1;\nEOF", True),
    ("Bash", "printf 'x' > q.sql 2>&1", True),
    ("bash", "psql -f a.sql | tee out.sql", True),
    ("Bash", "echo x > /dev/null.sql", True),
    ("Bash", "echo x 2>/dev/null>q.sql", True),
])
def test_shim_skips_shell_commands_that_write_no_file(tmp_path, tool,
                                                       command, runs):
    # A shell command with no `>` or `tee` can't write a file the checker
    # reads, so the shim stops before the uv start-up. The tool's output
    # (here an `ls -la` symlink arrow) is not mistaken for a redirect.
    event = json.dumps({"hook_event_name": "PostToolUse", "tool_name": tool,
                        "tool_input": {"command": command},
                        "tool_response": {"stdout": "a -> b"}})
    out = _shim(tmp_path, {"uv": FAKE_UV}, event)
    if out is not None:
        assert out.startswith("UV ") is runs, out
        if not runs:
            assert out == ""


def test_shim_falls_back_to_a_stale_engine_and_names_the_version(tmp_path):
    out = _shim(tmp_path, {"truequery": _fake_truequery("0.0.1")})
    if out is not None:
        assert out.startswith(f"PATH-ENGINE wants={_plugin_version()}")
        assert "Stop" in out


def _launcher(tmp_path, tools, *args):
    """Run plugin/bin/truequery the way the agent's Bash tool does, with
    only the given fake tools (plus a foreign `truequery`) on PATH."""
    import subprocess
    import sys
    if sys.platform == "win32":
        return None
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in {"truequery": "echo FOREIGN\n", **tools}.items():
        exe = bindir / name
        exe.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        exe.chmod(0o755)
    return subprocess.run(
        ["sh", os.path.join(PLUGIN, "bin", "truequery"), *args],
        capture_output=True, text=True, timeout=30,
        env={"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(bindir.parent)})


def test_launcher_runs_the_plugins_own_engine(tmp_path):
    # The agent's `truequery` must be this plugin's engine, not whatever
    # else is on PATH (an older install, another tool's tq).
    proc = _launcher(tmp_path, {"uv": FAKE_UV}, "review", "models/")
    if proc is not None:
        assert proc.returncode == 0
        assert "FOREIGN" not in proc.stdout
        engine = os.path.realpath(os.path.join(PLUGIN, "engine"))
        assert proc.stdout.strip() == (
            f"UV run --quiet --offline --project {os.path.dirname(engine)} "
            "--no-project --python /opt/py/python3 --with-editable "
            f"{engine} -- truequery review models/ input=")


def test_launcher_without_uv_says_how_to_fix_it(tmp_path):
    proc = _launcher(tmp_path, {})
    if proc is not None:
        assert proc.returncode == 127
        assert "FOREIGN" not in proc.stdout
        assert "docs.astral.sh/uv" in proc.stderr


def test_launcher_is_executable_in_git():
    import subprocess
    out = subprocess.run(["git", "ls-files", "-s", "plugin/bin/truequery"],
                         cwd=ROOT, capture_output=True, text=True).stdout
    assert out.startswith("100755"), out



def test_windows_launcher_runs_the_plugins_own_engine():
    with open(os.path.join(PLUGIN, "bin", "truequery.cmd"),
              encoding="utf-8") as handle:
        cmd = handle.read()
    assert ('"%TQUV%" run --quiet %TQOFF% --project "%TQROOT%" --no-project '
            '--python "%TQPY%" --with-editable "%TQROOT%\\engine" -- '
            'truequery %*') in cmd
    assert "docs.astral.sh/uv" in cmd and "exit /b 127" in cmd


def test_scripts_keep_their_line_endings_on_windows():
    # A CRLF checkout breaks sh scripts under Git Bash.
    with open(os.path.join(ROOT, ".gitattributes"), encoding="utf-8") as handle:
        rules = handle.read()
    for line in ("*.sh                  text eol=lf",
                 "plugin/bin/truequery  text eol=lf",
                 "*.cmd                 text eol=crlf"):
        assert line in rules
