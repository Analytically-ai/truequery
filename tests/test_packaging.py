"""The one packaging source and tools/build_packages.py (W1-2).

The build must leave plugin/ byte for byte as released (both marketplaces
install ./plugin), write the other packages deterministically, and
`--check` must fail on a hand-edited package file.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "build_packages.py"
# Every planned target whose target.py is in the tree. Once antigravity is
# combined in, the required CI jobs hold its package to a fresh build too.
PLANNED = ["claude", "muse", "codex", "cortex", "antigravity"]
PRESENT = [n for n in PLANNED
           if (ROOT / "packaging" / "targets" / n / "target.py").is_file()]
# The packages that run the published engine (everything outside plugin/).
PUBLISHED = ["codex", "cortex", "antigravity"]


def _tool():
    spec = importlib.util.spec_from_file_location("build_packages_tool", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pk():
    return _tool().load_packaging(ROOT)


@pytest.fixture(scope="module")
def source(pk):
    return pk.load_source(ROOT)


def _copy_repo(dest: Path) -> Path:
    """The parts of the repo a build reads and writes."""
    for rel in ("packaging", "packages", "plugin/.claude-plugin",
                "plugin/hooks", "plugin/skills", ".claude-plugin"):
        src = ROOT / rel
        if src.exists():
            shutil.copytree(src, dest / rel,
                            ignore=shutil.ignore_patterns("__pycache__"))
    init = Path("plugin/engine/src/truequery/__init__.py")
    (dest / init).parent.mkdir(parents=True)
    shutil.copy2(ROOT / init, dest / init)
    return dest


def _run(root: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOL), "--root", str(root), *args],
        capture_output=True, text=True, timeout=120)


def _tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()
            and "__pycache__" not in p.parts}


def _targets(*names):
    out = []
    for name in names:
        out += ["--target", name]
    return out


# ------------------------------------------------------------- the source


def test_version_comes_from_the_engine(source):
    from truequery import __version__
    assert source.version == __version__
    text = (ROOT / "packaging" / "source" / "manifest.yaml").read_text(
        encoding="utf-8")
    assert not re.search(r"^version:", text, re.MULTILINE)


def test_mcp_env_is_names_only(source):
    _, entry = source.mcp_server()
    assert entry["args"] == ["--from", f"truequery=={source.version}",
                             "truequery", "mcp"]
    for env in entry["env"]:
        assert set(env) <= {"name", "why"}


def test_a_value_in_mcp_env_is_refused(pk, tmp_path):
    root = _copy_repo(tmp_path)
    mcp = root / "packaging" / "source" / "mcp.yaml"
    mcp.write_text(mcp.read_text(encoding="utf-8").replace(
        "env: []", "env: [{name: SHOP_DSN, value: secret}]"),
        encoding="utf-8")
    with pytest.raises(pk.BuildError, match="never a value"):
        pk.load_source(root)


def test_plugin_matcher_covers_every_claude_and_muse_tool(source):
    pattern = re.compile(source.hooks["plugin"]["after_edit_matcher"].strip())
    for agent in source.hooks["plugin"]["agents"]:
        for tool in source.hook_agent(agent)["after_edit_tools"]:
            assert pattern.search(tool), (agent, tool)


def test_hook_harnesses_are_ones_the_engine_takes(source):
    cli = (ROOT / "plugin" / "engine" / "src" / "truequery" / "cli.py"
           ).read_text(encoding="utf-8")
    choices = re.search(r'p_hook\.add_argument\("--harness".*?choices=\[(.*?)\]',
                        cli, re.S).group(1)
    engine = set(re.findall(r'"(\w+)"', choices))
    for name, entry in source.hooks["agents"].items():
        if entry.get("harness"):
            assert entry["harness"] in engine, name


# ------------------------------------------------------------ plugin/ kept


def test_build_leaves_plugin_byte_for_byte(pk, source, tmp_path):
    outcomes = pk.build_into(source, tmp_path, ["claude", "muse"])
    assert not [o.error for o in outcomes if o.error]
    files = sorted({f for o in outcomes for f in o.files})
    assert files == ["plugin/.claude-plugin/plugin.json",
                     "plugin/hooks/hooks.json"]
    for rel in files:
        # A Windows checkout (core.autocrlf) may hold CRLF: same file to git.
        committed = (ROOT / rel).read_bytes().replace(b"\r\n", b"\n")
        assert (tmp_path / rel).read_bytes() == committed, rel


def test_marketplace_must_list_the_plugin(tmp_path):
    root = _copy_repo(tmp_path)
    market = root / ".claude-plugin" / "marketplace.json"
    data = json.loads(market.read_text(encoding="utf-8"))
    data["plugins"][0]["source"] = "./elsewhere"
    market.write_text(json.dumps(data), encoding="utf-8")
    proc = _run(root, "--no-validate", *_targets("claude"))
    assert proc.returncode == 1
    assert "must list truequery once, with source ./plugin" in proc.stdout


def test_two_targets_writing_one_file_differently_stop_the_build(pk, tmp_path):
    root = _copy_repo(tmp_path)
    muse = root / "packaging" / "targets" / "muse" / "target.py"
    muse.write_text(muse.read_text(encoding="utf-8").replace(
        "    return claude.build(source, out_dir)",
        "    paths = claude.build(source, out_dir)\n"
        "    paths[0].write_text('{}\\n')\n"
        "    return paths"), encoding="utf-8")
    src = pk.load_source(root)
    with pytest.raises(pk.BuildError, match="different contents"):
        pk.build_into(src, tmp_path / "out", ["claude", "muse"])


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_a_failed_build_keeps_the_committed_package(tmp_path):
    root = _copy_repo(tmp_path)
    before = _tree(root / "packages")
    folders = sorted(p.name for p in (root / "packages").iterdir())
    os.symlink(root / "packaging" / "README.md",
               root / "plugin" / "skills" / "truequery" / "linked.md")
    proc = _run(root, "--no-validate", *_targets("codex", "cortex"))
    assert proc.returncode == 1
    assert "a link in the skill folder" in proc.stdout
    assert _tree(root / "packages") == before
    assert sorted(p.name for p in (root / "packages").iterdir()) == folders


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
def test_the_build_never_writes_through_a_link(tmp_path):
    root = _copy_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.rmtree(root / "plugin" / "hooks")
    os.symlink(outside, root / "plugin" / "hooks")
    proc = _run(root, "--no-validate", *_targets("claude"))
    assert proc.returncode == 1
    assert "the build never writes through one" in proc.stdout
    assert list(outside.iterdir()) == []


# --------------------------------------------------------- determinism


def test_two_builds_give_the_same_bytes(tmp_path):
    root = _copy_repo(tmp_path)
    first = _run(root, "--no-validate", *_targets(*PRESENT))
    assert first.returncode == 0, first.stdout + first.stderr
    before = _tree(root)
    second = _run(root, "--no-validate", *_targets(*PRESENT))
    assert second.returncode == 0
    assert _tree(root) == before


def test_every_planned_target_is_present():
    # All five are in the tree, so the test below holds each one's
    # committed package to a fresh build in the required CI jobs.
    assert PRESENT == PLANNED


def test_committed_packages_match_a_fresh_build():
    proc = _run(ROOT, "--check", *_targets(*PRESENT))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Committed packages match a fresh build." in proc.stdout


def test_check_fails_on_a_hand_edited_package_file(tmp_path):
    root = _copy_repo(tmp_path)
    skill = root / "packages" / "codex" / "skills" / "truequery" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "edited\n",
                     encoding="utf-8")
    proc = _run(root, "--check", *_targets(*PRESENT))
    assert proc.returncode == 1
    assert "codex: packages/codex/skills/truequery/SKILL.md: differs" \
        in proc.stdout


def test_check_fails_on_a_hand_edited_plugin_manifest(tmp_path):
    root = _copy_repo(tmp_path)
    manifest = root / "plugin" / ".claude-plugin" / "plugin.json"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        '"license": "Apache-2.0"', '"license": "MIT"'), encoding="utf-8")
    proc = _run(root, "--check", *_targets(*PRESENT))
    assert proc.returncode == 1
    assert "claude: plugin/.claude-plugin/plugin.json: differs" in proc.stdout


def test_check_fails_on_a_stale_or_missing_file(tmp_path):
    root = _copy_repo(tmp_path)
    (root / "packages" / "cortex" / "extra.txt").write_text("x\n")
    (root / "packages" / "codex" / ".mcp.json").unlink()
    proc = _run(root, "--check", *_targets(*PRESENT))
    assert proc.returncode == 1
    assert "cortex: packages/cortex/extra.txt: not in a fresh build" \
        in proc.stdout
    assert "codex: packages/codex/.mcp.json: missing" in proc.stdout


@pytest.mark.skipif(os.name != "posix", reason="file modes")
def test_check_fails_when_a_launcher_loses_its_exec_bit(tmp_path):
    root = _copy_repo(tmp_path)
    (root / "packages" / "codex" / "bin" / "truequery").chmod(0o644)
    proc = _run(root, "--check", *_targets("codex"))
    assert proc.returncode == 1
    assert "packages/codex/bin/truequery: differs" in proc.stdout


def test_check_accepts_crlf_from_a_windows_checkout(tmp_path):
    root = _copy_repo(tmp_path)
    skill = root / "packages" / "cortex" / "skills" / "truequery" / "flow.md"
    # A Windows runner may have checked the file out with CRLF already: go
    # through LF first, so the file ends up with CRLF exactly once.
    lf = skill.read_bytes().replace(b"\r\n", b"\n")
    skill.write_bytes(lf.replace(b"\n", b"\r\n"))
    proc = _run(root, "--check", *_targets("cortex"))
    assert proc.returncode == 0, proc.stdout


def test_check_does_not_write(tmp_path):
    root = _copy_repo(tmp_path)
    (root / "packages" / "codex" / ".mcp.json").write_text("{}\n")
    before = _tree(root)
    _run(root, "--check", *_targets(*PRESENT))
    assert _tree(root) == before


def test_a_missing_target_fails_the_check(tmp_path):
    root = _copy_repo(tmp_path)
    shutil.rmtree(root / "packaging" / "targets" / "cortex")
    proc = _run(root, "--check", *_targets("claude", "cortex"))
    assert proc.returncode == 1
    assert "cortex: target missing" in proc.stdout


def test_all_targets_include_the_planned_five(pk):
    names = pk.target_names(ROOT)
    assert names[:5] == ["claude", "muse", "codex", "cortex", "antigravity"]


def test_an_unexpected_error_in_a_target_leaves_no_build_folder(tmp_path):
    root = _copy_repo(tmp_path)
    hooks = root / "packaging" / "source" / "hooks.yaml"
    hooks.write_text(hooks.read_text(encoding="utf-8").replace(
        "    after_edit_tools: [apply_patch, Bash]\n", ""), encoding="utf-8")
    before = _tree(root / "packages")
    folders = sorted(p.name for p in (root / "packages").iterdir())
    proc = _run(root, "--no-validate", *_targets("codex"))
    assert proc.returncode == 1
    assert "codex" in proc.stdout and "the target failed: KeyError" \
        in proc.stdout
    assert sorted(p.name for p in (root / "packages").iterdir()) == folders
    assert _tree(root / "packages") == before


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
@pytest.mark.parametrize("link", ["folder", "outside-file", "sibling"])
def test_check_reports_a_committed_link(tmp_path, link):
    root = _copy_repo(tmp_path)
    pkg = root / "packages" / "codex"
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n")
    if link == "folder":
        os.symlink(tmp_path, pkg / "linkdir")
        rel = "packages/codex/linkdir"
    elif link == "outside-file":
        os.symlink(outside, pkg / "linked.txt")
        rel = "packages/codex/linked.txt"
    else:
        (pkg / ".mcp.json").unlink()
        os.symlink(root / "packages" / "cortex" / ".mcp.json",
                   pkg / ".mcp.json")
        rel = "packages/codex/.mcp.json"
    proc = _run(root, "--check", *_targets("codex"))
    assert proc.returncode == 1, proc.stdout
    assert "Traceback" not in proc.stderr
    assert f"codex: {rel}: a link, not in a fresh build" in proc.stdout
    assert proc.stdout.count(rel + ":") == 1


@pytest.mark.skipif(os.name != "posix", reason="symlinks")
@pytest.mark.parametrize("which", ["packages", "plugin"])
def test_a_linked_packages_or_plugin_folder_is_refused(tmp_path, which):
    root = _copy_repo(tmp_path)
    real = tmp_path / "elsewhere"
    shutil.move(str(root / which), str(real))
    os.symlink(real, root / which)
    before = _tree(real)
    target = "codex" if which == "packages" else "claude"
    proc = _run(root, "--no-validate", *_targets(target))
    assert proc.returncode == 1
    assert f"{which} is a link; the build never writes through one" \
        in proc.stdout
    assert _tree(real) == before
    proc = _run(root, "--check", *_targets(target))
    assert proc.returncode == 1
    assert f"{which}: a link; a committed package is a plain folder" \
        in proc.stdout


def test_check_reports_junk_committed_into_a_package(tmp_path):
    root = _copy_repo(tmp_path)
    pkg = root / "packages" / "cortex"
    (pkg / ".DS_Store").write_bytes(b"\0")
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0")
    proc = _run(root, "--check", *_targets("cortex"))
    assert proc.returncode == 1
    assert "packages/cortex/.DS_Store: not in a fresh build" in proc.stdout
    assert ("packages/cortex/__pycache__/x.cpython-312.pyc: not in a fresh "
            "build") in proc.stdout


@pytest.mark.parametrize("version", ["0.5.0; rm -rf x", "0.5.0 x", "$(id)",
                                     "0.5", "v0.5.0", "",
                                     "\u0660.\u0665.\u0660", "\uff10.5.0"])
def test_a_version_that_isnt_plain_is_refused(tmp_path, version):
    root = _copy_repo(tmp_path)
    init = root / "plugin" / "engine" / "src" / "truequery" / "__init__.py"
    init.write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    proc = _run(root, "--no-validate", *_targets("codex"))
    if version == "0.5":
        assert proc.returncode == 0  # a plain PEP 440 version
        return
    assert proc.returncode == 2
    assert "is not a plain version" in proc.stderr or (
        "no __version__ line" in proc.stderr)


@pytest.mark.parametrize("version", ["0.6.0", "0.6.0b1", "1.0.0rc2",
                                     "0.6.0.post1", "0.7.0.dev3"])
def test_plain_versions_are_accepted(pk, version):
    assert pk._PEP440.fullmatch(version)


@pytest.mark.parametrize("version", ["0.5.0\n", "0.5.0\n truequery x",
                                     "\u0660.5.0", "0.5.0+local"])
def test_versions_with_newlines_or_other_digits_are_refused(pk, version):
    assert not pk._PEP440.fullmatch(version)


@pytest.mark.parametrize("name", ["../../etc", "Codex", "codex/..", "",
                                  "-x", "a b", "codex\n"])
def test_target_names_are_folders_under_targets_only(tmp_path, name):
    root = _copy_repo(tmp_path)
    evil = tmp_path / "etc"
    evil.mkdir(exist_ok=True)
    (evil / "target.py").write_text("raise SystemExit('ran')\n")
    proc = _run(root, "--no-validate", f"--target={name}")
    assert "ran" not in proc.stdout + proc.stderr
    assert "is not a target name" in proc.stdout
    assert proc.returncode == 1


def test_codex_subtitle_fits_its_limit(source):
    manifest = json.loads((ROOT / "packages" / "codex" / ".codex-plugin" /
                           "plugin.json").read_text())
    assert len(manifest["interface"]["shortDescription"]) <= 30


def test_skill_version_comes_from_the_engine(tmp_path):
    """generate_skill.py stamps the engine's version, so a release is:
    bump the engine, generate, build (no second build)."""
    text = (ROOT / "tools" / "generate_skill.py").read_text(encoding="utf-8")
    assert "__init__.py" in text and "PLUGIN_JSON" not in text


# ------------------------------------------------------ package contents


@pytest.mark.parametrize("name", PUBLISHED)
def test_packages_run_the_published_engine_only(name, source):
    pkg = ROOT / "packages" / name
    text = "\n".join(p.read_text(encoding="utf-8")
                     for p in sorted(pkg.rglob("*")) if p.is_file())
    assert f"truequery=={source.version}" in text
    for bad in ("plugin/engine", "/Users/", "C:\\", "--with-editable",
                "CLAUDE_PLUGIN_ROOT"):
        assert bad not in text, (name, bad)


@pytest.mark.parametrize("name", PUBLISHED)
def test_packages_carry_the_skill_unchanged(name, source):
    pkg = ROOT / "packages" / name / "skills" / "truequery"
    for rel in source.skill_files():
        assert (pkg / rel).read_bytes() == (source.skill_dir / rel
                                            ).read_bytes(), rel
    assert sorted(p.relative_to(pkg) for p in pkg.rglob("*")
                  if p.is_file()) == source.skill_files()


@pytest.mark.parametrize("name", PUBLISHED)
def test_the_skill_fallback_launcher_exists(name, source):
    skill = (ROOT / "packages" / name / "skills" / "truequery" / "SKILL.md"
             ).read_text(encoding="utf-8")
    assert "`../../bin/truequery`" in skill
    launcher = ROOT / "packages" / name / "bin" / "truequery"
    text = launcher.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n")
    assert f'uvx --from "truequery=={source.version}" truequery "$@"' in text
    if os.name == "posix":
        assert os.access(launcher, os.X_OK)
    cmd = (ROOT / "packages" / name / "bin" / "truequery.cmd").read_bytes()
    assert b"\r\n" in cmd and b"\n" not in cmd.replace(b"\r\n", b"")


@pytest.mark.skipif(shutil.which("sh") is None or os.name != "posix",
                    reason="needs sh")
def test_launcher_says_what_to_do_without_uvx(tmp_path):
    env = {"PATH": str(tmp_path)}  # no uvx here
    for tool in ("sh",):
        os.symlink(shutil.which(tool), tmp_path / tool)
    proc = subprocess.run(
        [shutil.which("sh"), str(ROOT / "packages" / "codex" / "bin" /
                                 "truequery"), "--version"],
        capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 127
    assert "Install uv from https://docs.astral.sh/uv/" in proc.stderr


def test_codex_package_shape(source):
    pkg = ROOT / "packages" / "codex"
    manifest = json.loads((pkg / ".codex-plugin" / "plugin.json").read_text())
    assert manifest["name"] == "truequery"
    assert manifest["version"] == source.version
    for key in ("skills", "mcpServers", "hooks"):
        target = pkg / manifest[key]
        assert manifest[key].startswith("./") and target.exists(), key
    assert manifest["interface"]["displayName"] == "TrueQuery"
    mcp = json.loads((pkg / ".mcp.json").read_text())
    assert mcp["mcpServers"]["truequery"]["command"] == "uvx"
    hooks = json.loads((pkg / "hooks" / "hooks.json").read_text())["hooks"]
    assert sorted(hooks) == ["PostToolUse", "SessionStart", "Stop"]
    for groups in hooks.values():
        for handler in groups[0]["hooks"]:
            assert handler["command"] == (
                f"uvx --from truequery=={source.version} truequery hook "
                "--harness codex")
    matcher = re.compile(hooks["PostToolUse"][0]["matcher"])
    assert matcher.search("apply_patch") and matcher.search("Bash")
    assert not matcher.search("Read")


def test_cortex_package_shape(source):
    pkg = ROOT / "packages" / "cortex"
    manifest = json.loads((pkg / ".cortex-plugin" / "plugin.json").read_text())
    assert manifest == {
        "author": {"name": "Analytically.ai", "url": "https://analytically.ai"},
        "description": source.manifest["description"],
        "name": "truequery", "version": source.version}
    mcp = json.loads((pkg / ".mcp.json").read_text())
    assert mcp["mcpServers"]["truequery"]["type"] == "stdio"
    assert not (pkg / "hooks").exists()  # no Cortex harness yet (W1-5)


# ------------------------------------------------------------ validators


def test_a_missing_validator_is_skipped_not_passed(pk, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    for name in PRESENT:
        target = pk.load_target(ROOT, name)
        result = target.validate(ROOT / target.output)
        assert result.status == "skipped", (name, result)
        assert result.detail.startswith("skipped: ")


def test_a_failing_validator_fails(pk, tmp_path):
    fake = tmp_path / ("fakevalidate.cmd" if os.name == "nt"
                       else "fakevalidate")
    if os.name == "nt":
        fake.write_text("@echo off\r\necho bad\r\nexit /b 3\r\n")
    else:
        fake.write_text("#!/bin/sh\necho bad\nexit 3\n")
        fake.chmod(0o755)
    result = pk.run_validator([str(fake)])
    assert result.status == "failed" and "exit 3" in result.detail
    assert "bad" in result.output


def test_muse_fails_on_an_error_diagnostic(pk, monkeypatch, tmp_path):
    if os.name == "nt":
        pytest.skip("sh script")
    fake = tmp_path / "muse"
    fake.write_text("#!/bin/sh\necho 'diagnostic=x severity=error msg=y'\n"
                    "echo 'valid\ttruequery'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    result = pk.load_target(ROOT, "muse").validate(ROOT / "plugin")
    assert result.status == "failed" and "error" in result.detail


def test_result_status_is_checked(pk):
    with pytest.raises(ValueError):
        pk.Result("ok", "nope")


# ----------------------------------------------------------- the workflow


def test_ci_workflow_runs_the_check():
    text = (ROOT / ".github" / "workflows" / "packages.yml").read_text(
        encoding="utf-8")
    assert "python tools/build_packages.py --check" in text
    assert "ubuntu-latest" in text
