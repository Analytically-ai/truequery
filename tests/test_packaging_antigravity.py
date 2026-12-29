"""Tests for the Antigravity package target (W1-4 step 1)."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "build_packages.py"


def _tool():
    spec = importlib.util.spec_from_file_location("build_packages_tool_ag", TOOL)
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


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()
            and "__pycache__" not in p.parts}


def test_antigravity_target_interface(pk):
    target = pk.load_target(ROOT, "antigravity")
    assert target.output == "packages/antigravity"
    assert target.manages == "tree"


def test_antigravity_package_shape(source):
    pkg = ROOT / "packages" / "antigravity"
    manifest = json.loads((pkg / "plugin.json").read_text(encoding="utf-8"))
    assert manifest == {
        "author": {"name": "Analytically.ai", "url": "https://analytically.ai"},
        "description": source.manifest["description"],
        "displayName": source.manifest["display_name"],
        "homepage": source.manifest["homepage"],
        "keywords": list(source.manifest["keywords"]),
        "license": source.manifest["license"],
        "name": "truequery",
        "repository": source.manifest["repository"],
        "version": source.version,
    }
    mcp = json.loads((pkg / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp == {
        "mcpServers": {
            "truequery": {
                "command": "uvx",
                "args": ["--from", f"truequery=={source.version}",
                         "truequery", "mcp"],
            }
        }
    }
    assert "env" not in mcp["mcpServers"]["truequery"]
    hooks = json.loads((pkg / "hooks.json").read_text(encoding="utf-8"))
    expected_cmd = f"uvx --from truequery=={source.version} truequery hook --harness antigravity"
    assert list(hooks.keys()) == ["truequery"]
    spec = hooks["truequery"]
    assert spec["SessionStart"] == [{"type": "command", "command": expected_cmd}]
    assert spec["Stop"] == [{"type": "command", "command": expected_cmd}]
    assert len(spec["PostToolUse"]) == 1
    post = spec["PostToolUse"][0]
    assert post["hooks"] == [{"type": "command", "command": expected_cmd}]
    for tool in ("write_file", "edit_file", "run_command"):
        assert tool in post["matcher"]


def test_antigravity_runs_published_engine_only(source):
    pkg = ROOT / "packages" / "antigravity"
    text = "\n".join(p.read_text(encoding="utf-8")
                     for p in sorted(pkg.rglob("*")) if p.is_file())
    assert f"truequery=={source.version}" in text
    for bad in ("plugin/engine", "/Users/", "C:\\", "--with-editable",
                "CLAUDE_PLUGIN_ROOT", "${env:"):
        assert bad not in text, bad


def test_antigravity_carries_skill_unchanged(source):
    pkg_skill = ROOT / "packages" / "antigravity" / "skills" / "truequery"
    for rel in source.skill_files():
        assert (pkg_skill / rel).read_bytes() == (
            source.skill_dir / rel).read_bytes(), rel
    assert sorted(p.relative_to(pkg_skill) for p in pkg_skill.rglob("*")
                  if p.is_file()) == source.skill_files()


def test_antigravity_launchers(source):
    pkg = ROOT / "packages" / "antigravity"
    skill = (pkg / "skills" / "truequery" / "SKILL.md").read_text(
        encoding="utf-8")
    assert "`../../bin/truequery`" in skill
    launcher = pkg / "bin" / "truequery"
    text = launcher.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n")
    assert f'uvx --from "truequery=={source.version}" truequery "$@"' in text
    if os.name == "posix":
        assert os.access(launcher, os.X_OK)
    cmd = (pkg / "bin" / "truequery.cmd").read_bytes()
    assert b"\r\n" in cmd and b"\n" not in cmd.replace(b"\r\n", b"")


def test_antigravity_two_builds_identical(tmp_path):
    root = _copy_repo(tmp_path)
    first = _run(root, "--no-validate", "--target", "antigravity")
    assert first.returncode == 0, first.stdout + first.stderr
    before = _tree(root / "packages" / "antigravity")
    second = _run(root, "--no-validate", "--target", "antigravity")
    assert second.returncode == 0, second.stdout + second.stderr
    assert _tree(root / "packages" / "antigravity") == before


def test_all_five_committed_packages_match_check():
    proc = _run(ROOT, "--check")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Committed packages match a fresh build." in proc.stdout


def test_antigravity_check_fails_on_hand_edit_and_stale_file(tmp_path):
    root = _copy_repo(tmp_path)
    manifest = root / "packages" / "antigravity" / "plugin.json"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        '"license": "Apache-2.0"', '"license": "MIT"'), encoding="utf-8")
    (root / "packages" / "antigravity" / "stale.txt").write_text(
        "extra\n", encoding="utf-8")
    proc = _run(root, "--check", "--target", "antigravity")
    assert proc.returncode == 1
    assert "antigravity: packages/antigravity/plugin.json: differs" \
        in proc.stdout
    assert "antigravity: packages/antigravity/stale.txt: not in a fresh build" \
        in proc.stdout


def test_antigravity_omits_env_even_when_mcp_yaml_lists_names(pk, tmp_path):
    root = _copy_repo(tmp_path)
    mcp_yaml = root / "packaging" / "source" / "mcp.yaml"
    mcp_yaml.write_text(mcp_yaml.read_text(encoding="utf-8").replace(
        "env: []", "env: [{name: SHOP_DSN, why: database URL}]"),
        encoding="utf-8")
    src = pk.load_source(root)
    out = tmp_path / "built"
    out.mkdir()
    pk.load_target(root, "antigravity").build(src, out)
    mcp = json.loads((out / "mcp_config.json").read_text(encoding="utf-8"))
    assert "env" not in mcp["mcpServers"]["truequery"]


def test_antigravity_requires_hooks_harness_in_source(pk, tmp_path):
    root = _copy_repo(tmp_path)
    hooks_yaml = root / "packaging" / "source" / "hooks.yaml"
    hooks_yaml.write_text(
        hooks_yaml.read_text(encoding="utf-8").replace(
            "harness: antigravity", "harness: null"
        ),
        encoding="utf-8",
    )
    src = pk.load_source(root)
    with pytest.raises(pk.BuildError, match="antigravity needs an entry with harness"):
        pk.load_target(root, "antigravity").build(src, tmp_path / "out")


def test_antigravity_missing_validator_is_skipped(pk, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    result = pk.load_target(ROOT, "antigravity").validate(
        ROOT / "packages" / "antigravity")
    assert result.status == "skipped"
    assert result.detail == "skipped: agy not installed"


@pytest.mark.skipif(shutil.which("agy") is None, reason="agy not installed")
def test_antigravity_strict_validator_passes(pk):
    result = pk.load_target(ROOT, "antigravity").validate(
        ROOT / "packages" / "antigravity")
    assert result.status == "passed", result.output
    assert "--strict" in result.command
