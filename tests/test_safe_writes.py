"""No write TrueQuery makes inside a project goes through a symbolic link.

For each guarded write: a link to an outside folder and a link to an
outside file. The outside target must stay byte for byte the same with no
new file; the message (or receipt line) says what was not written; hooks
exit 0 and say nothing about it.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

import truequery.hook as hook
from truequery import cli
from truequery import safewrite as SW
from truequery import std_registry

pytestmark = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt",
    reason="needs POSIX symbolic links")

NOW = "2026-10-02T00:00:00Z"
ORIGINAL = "the user's own file\n"


def snapshot(folder: Path) -> dict:
    return {str(p.relative_to(folder)): p.read_bytes()
            for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.fixture
def outside(tmp_path):
    """An outside folder holding one file; returns (folder, file, before)."""
    folder = tmp_path / "outside"
    folder.mkdir()
    target = folder / "target.txt"
    target.write_text(ORIGINAL, encoding="utf-8")
    (folder / ".gitignore").write_text("keep-me\n", encoding="utf-8")
    return folder, target, snapshot(folder)


def unchanged(outside) -> bool:
    folder, _target, before = outside
    return snapshot(folder) == before


def tq(capsys, root: Path, *argv: str):
    old = os.getcwd()
    os.chdir(root)
    try:
        code = cli.main(list(argv))
    finally:
        os.chdir(old)
    out = capsys.readouterr()
    return code, out.out, out.err


def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "contracts").mkdir()
    (root / "DATA.md").write_text(
        "# Data\n\n```tq-config\ndialect: duckdb\n```\n", encoding="utf-8")
    (root / "data" / "orders.csv").write_text(
        "order_id,status\n1,paid\n2,paid\n", encoding="utf-8")
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: orders\nkind: files\n"
        "location: {path: data/orders*.csv, format: csv}\n"
        "grain: one row per order\nkeys: [order_id]\ncolumns:\n"
        "  order_id: {type: string}\n  status: {type: string}\n",
        encoding="utf-8")
    return root


# -- the helper -----------------------------------------------------------------
def test_helper_refuses_links_and_allows_plain_paths(tmp_path, outside):
    folder, target, _ = outside
    root = tmp_path / "proj"
    (root / "a").mkdir(parents=True)
    os.symlink(folder, root / "linked")
    os.symlink(target, root / "a" / "f")
    os.symlink(tmp_path / "nowhere", root / "a" / "dangling")
    for path, shown in ((root / "linked" / "x", "linked"),
                        (root / "linked", "linked"),
                        (root / "a" / "f", "a/f"),
                        (root / "a" / "dangling", "a/dangling")):
        with pytest.raises(SW.UnsafePathError) as exc:
            SW.check(str(root), str(path))
        assert str(exc.value) == f"`{shown}` is a symbolic link"
    with pytest.raises(SW.UnsafePathError, match="outside the project"):
        SW.check(str(root), str(tmp_path / "elsewhere"))
    SW.makedirs(str(root), str(root / "b" / "c"))
    with SW.open_text(str(root), str(root / "b" / "c" / "n.txt"), "x") as h:
        h.write("new\n")
    SW.replace_text(str(root), str(root / "b" / "r.json"), "{}\n")
    assert (root / "b" / "r.json").read_text() == "{}\n"
    assert not list((root / "b").glob("*.tmp"))
    with pytest.raises(SW.UnsafePathError):
        SW.makedirs(str(root), str(root / "linked" / "deeper"))
    assert unchanged(outside)


# -- verify: evidence -----------------------------------------------------------
@pytest.mark.parametrize("link", ["folder", "file"])
def test_verify_does_not_write_evidence_through_a_link(tmp_path, capsys,
                                                        outside, link):
    pytest.importorskip("duckdb")
    root = project(tmp_path)
    folder, target, _ = outside
    if link == "folder":
        os.symlink(folder, root / ".truequery")
        shown = ".truequery"
    else:
        (root / ".truequery").mkdir()
        os.symlink(target, root / ".truequery" / "evidence.jsonl")
        shown = ".truequery/evidence.jsonl"
    code, out, err = tq(capsys, root, "verify", "--now", NOW)
    assert code == 0, out + err
    assert f"Evidence     not written: `{shown}` is a symbolic link" in out
    assert unchanged(outside)
    code, out, _ = tq(capsys, root, "verify", "--now", NOW, "--json")
    assert code == 0
    assert json.loads(out)["evidence"]["not_written"] == \
        f"`{shown}` is a symbolic link"
    assert unchanged(outside)


def test_verify_skips_a_linked_gitignore_but_keeps_evidence(tmp_path, capsys,
                                                            outside):
    pytest.importorskip("duckdb")
    root = project(tmp_path)
    (root / ".truequery").mkdir()
    os.symlink(outside[0] / ".gitignore", root / ".truequery" / ".gitignore")
    code, out, _ = tq(capsys, root, "verify", "--now", NOW)
    assert code == 0
    assert "Evidence     .truequery/evidence.jsonl (+" in out
    assert unchanged(outside)


def test_verify_writes_evidence_as_before_without_links(tmp_path, capsys):
    pytest.importorskip("duckdb")
    root = project(tmp_path)
    code, out, _ = tq(capsys, root, "verify", "--now", NOW)
    assert code == 0
    assert "Evidence     .truequery/evidence.jsonl (+" in out
    assert (root / ".truequery" / "evidence.jsonl").stat().st_size > 0
    assert "evidence.jsonl" in (root / ".truequery" / ".gitignore").read_text()


# -- hooks: session state -------------------------------------------------------
class Args:
    harness, event, log_file, scope = "claude", "auto", None, "project"


def _hook(root: Path, monkeypatch):
    target = root / "q.sql"
    target.write_text("DELETE FROM t;\n", encoding="utf-8")
    monkeypatch.chdir(root)
    payload = json.dumps({"hook_event_name": "PostToolUse",
                          "tool_name": "Write",
                          "tool_input": {"file_path": str(target)}})
    monkeypatch.setattr(hook, "read_stdin", lambda timeout=5.0: payload)
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    return hook.main(Args()), out.getvalue()


@pytest.fixture
def immediate(monkeypatch):
    slug = "sql/unguarded-update-delete"
    monkeypatch.setitem(std_registry.RECORDS, slug,
                        dict(std_registry.RECORDS[slug], tier="immediate"))


@pytest.mark.parametrize("link", ["folder", "session", "gitignore"])
def test_hook_skips_session_state_through_a_link(tmp_path, monkeypatch,
                                                 capsys, outside, immediate,
                                                 link):
    root = tmp_path / "proj"
    root.mkdir()
    folder, target, _ = outside
    if link == "folder":
        os.symlink(folder, root / ".truequery")
    else:
        (root / ".truequery").mkdir()
        name = "session.json" if link == "session" else ".gitignore"
        os.symlink(target, root / ".truequery" / name)
    for run in range(2):
        code, out = _hook(root, monkeypatch)
        assert code == 0
        if run == 0 or link != "gitignore":
            # Said again on the second run: dedup degrades.
            assert "[TrueQuery] 1 new finding(s) in q.sql" in out
        else:  # only .gitignore skipped: session.json still kept
            assert "still open: sql/unguarded-update-delete" in out
        assert "symbolic" not in out
        assert capsys.readouterr().err == ""
    assert unchanged(outside)


def test_hook_writes_session_as_before_without_links(tmp_path, monkeypatch,
                                                     immediate):
    root = tmp_path / "proj"
    root.mkdir()
    code, out = _hook(root, monkeypatch)
    assert code == 0 and "1 new finding(s)" in out
    assert json.loads((root / ".truequery" / "session.json").read_text())
    assert "session.json" in (root / ".truequery" / ".gitignore").read_text()
    code, out = _hook(root, monkeypatch)
    assert code == 0 and "1 new finding(s)" not in out  # said once


# -- commands the user runs -----------------------------------------------------
@pytest.mark.parametrize("link", ["folder", "file"])
def test_init_refuses_and_writes_nothing(tmp_path, capsys, outside, link):
    root = tmp_path / "proj"
    root.mkdir()
    folder, target, _ = outside
    if link == "folder":
        os.symlink(folder, root / "contracts")
        argv, shown = ("init",), "contracts"
    else:
        os.symlink(target, root / "DATA.md")
        argv, shown = ("init", "--force"), "DATA.md"
    code, out, err = tq(capsys, root, *argv)
    assert code == 2 and out == ""
    assert err == (f"truequery: init: nothing written: `{shown}` is a "
                   "symbolic link\n")
    assert sorted(os.listdir(root)) == [shown]
    assert unchanged(outside)


def test_init_keeps_a_linked_data_md_it_doesnt_write(tmp_path, capsys,
                                                     outside):
    root = tmp_path / "proj"
    root.mkdir()
    os.symlink(outside[1], root / "DATA.md")
    code, out, _ = tq(capsys, root, "init")
    assert code == 0 and "kept " in out
    assert unchanged(outside)


@pytest.mark.parametrize("link", ["folder", "file"])
def test_init_from_refuses_and_writes_nothing(tmp_path, capsys, outside,
                                              link):
    root = tmp_path / "proj"
    (root / "d").mkdir(parents=True)
    (root / "d" / "x.csv").write_text("id,name\n1,a\n2,b\n", encoding="utf-8")
    folder, target, _ = outside
    if link == "folder":
        os.symlink(folder, root / "contracts")
    else:
        (root / "contracts").mkdir()
        os.symlink(target, root / "contracts" / "x.yaml")
    code, out, err = tq(capsys, root, "init", "--from", "d")
    if link == "folder":
        assert code == 2 and out == ""
        assert err == ("truequery: init: nothing written: `contracts` is a "
                       "symbolic link\n")
        assert not (root / "DATA.md").exists()
    else:  # an existing contract file: kept, never written over
        assert code == 0, err
        assert "1 kept" in out
    assert unchanged(outside)


@pytest.mark.parametrize("link", ["folder", "file"])
def test_scaffold_refuses_and_writes_nothing(tmp_path, capsys, outside,
                                             link):
    root = project(tmp_path)
    folder, target, _ = outside
    if link == "folder":
        os.symlink(folder, root / "pipeline")
        argv, shown = ("scaffold", "orders"), "pipeline"
    else:
        (root / "pipeline").mkdir()
        os.symlink(target, root / "pipeline" / "orders_io.py")
        argv, shown = ("scaffold", "orders", "--force"), "pipeline/orders_io.py"
    code, out, err = tq(capsys, root, *argv)
    assert code == 2 and out == ""
    assert err == (f"truequery: scaffold: nothing written: `{shown}` is a "
                   "symbolic link\n")
    assert unchanged(outside)
    if link == "file":
        assert os.listdir(root / "pipeline") == ["orders_io.py"]


@pytest.mark.parametrize("link", ["folder", "file"])
def test_ignore_add_refuses(tmp_path, capsys, outside, link):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "q.sql").write_text("DELETE FROM t;\n", encoding="utf-8")
    folder, target, _ = outside
    if link == "folder":
        os.symlink(folder, root / ".truequery")
        shown = ".truequery"
    else:
        (root / ".truequery").mkdir()
        os.symlink(target, root / ".truequery" / "ignores.json")
        shown = ".truequery/ignores.json"
    code, out, err = tq(capsys, root, "ignore", "add",
                        "sql/unguarded-update-delete", "q.sql:1",
                        "--reason", "x")
    assert code == 2 and out == ""
    assert err == (f"truequery: ignore add: not written: `{shown}` is a "
                   "symbolic link\n")
    assert unchanged(outside)


@pytest.mark.parametrize("answer", ["--no", "--yes"])
def test_setup_data_refuses_a_linked_data_md(tmp_path, capsys, outside,
                                             answer):
    root = tmp_path / "proj"
    root.mkdir()
    os.symlink(outside[1], root / "DATA.md")
    code, out, err = tq(capsys, root, "setup", "data", answer)
    assert code == 2 and out == ""
    assert err == ("truequery: setup data: nothing changed: `DATA.md` is a "
                   "symbolic link\n")
    assert unchanged(outside)


def test_setup_data_refuses_a_data_md_in_a_linked_folder(tmp_path, capsys,
                                                         outside):
    # Only DATA.md at the project root is written; a link elsewhere in the
    # project doesn't matter to `setup data`.
    root = tmp_path / "proj"
    root.mkdir()
    os.symlink(outside[0], root / "linked")
    code, out, err = tq(capsys, root, "setup", "data", "--no")
    assert code == 0 and err == ""
    assert unchanged(outside)


def test_rules_set_refuses_a_linked_data_md(tmp_path, capsys, outside):
    root = tmp_path / "proj"
    root.mkdir()
    outside[1].write_text("# Data\n\n```tq-config\ndialect: duckdb\n```\n",
                          encoding="utf-8")
    before = snapshot(outside[0])
    os.symlink(outside[1], root / "DATA.md")
    code, out, err = tq(capsys, root, "rules", "set",
                        "sql/unguarded-update-delete", "--enabled", "off")
    assert code == 2 and out == ""
    assert err == ("truequery: rules set: not written: `DATA.md` is a "
                   "symbolic link\n")
    assert snapshot(outside[0]) == before


@pytest.mark.parametrize("link", ["folder", "file"])
def test_install_refuses_a_linked_project_config(tmp_path, capsys, outside,
                                                 link, monkeypatch):
    monkeypatch.setattr(hook, "_plugin_enabled", lambda args: None)
    root = tmp_path / "proj"
    root.mkdir()
    folder, target, _ = outside
    if link == "folder":
        os.symlink(folder, root / ".claude")
        shown = ".claude"
    else:
        (root / ".claude").mkdir()
        target.write_text("{}\n", encoding="utf-8")
        os.symlink(target, root / ".claude" / "settings.local.json")
        shown = ".claude/settings.local.json"
    before = snapshot(folder)
    code, out, err = tq(capsys, root, "install", "--harness", "claude")
    assert code == 2 and out == ""
    assert err == (f"truequery install: not written: `{shown}` is a "
                   "symbolic link. Nothing was changed.\n")
    assert snapshot(folder) == before


# -- fix round: `..` below the root, repository-supplied names ------------------

def _outside_a(tmp_path: Path):
    """outside/ with a sub-folder a/ and one file, and its snapshot."""
    folder = tmp_path / "outside"
    (folder / "a").mkdir(parents=True)
    (folder / "target.txt").write_text(ORIGINAL, encoding="utf-8")
    return folder, snapshot(folder)


def test_helper_refuses_dotdot_below_the_root(tmp_path):
    root = tmp_path / "proj"
    (root / "contracts").mkdir(parents=True)
    folder, before = _outside_a(tmp_path)
    os.symlink("../outside/a", root / "lnk")
    sneaky = os.path.join(str(root), "contracts", "..", "lnk", "..", "x.yaml")
    with pytest.raises(SW.UnsafePathError, match=r"contains `\.\.`"):
        SW.check(str(root), sneaky)
    with pytest.raises(SW.UnsafePathError):
        SW.open_text(str(root), sneaky, "x")
    with pytest.raises(SW.UnsafePathError):
        SW.makedirs(str(root), os.path.join(str(root), "lnk", "..", "y"))
    assert snapshot(folder) == before and sorted(os.listdir(folder)) == [
        "a", "target.txt"]
    assert sorted(os.listdir(root)) == ["contracts", "lnk"]
    # The path checked is the one used; a root spelled with `..` still works.
    old = os.getcwd()
    os.chdir(root / "contracts")
    try:
        assert SW.check("..", os.path.join("..", "contracts", "ok.yaml")) == \
            str(root / "contracts" / "ok.yaml")
    finally:
        os.chdir(old)


@pytest.mark.parametrize("name,reason", [
    ("../lnk/../pwn", "contains `/`"), ("a\\b", "contains `\\`"),
    ("a..b", "contains `..`"), (".hidden", "starts with `.`"),
    ("c:x", "contains `:`"), ("orders", None)])
def test_bad_name(name, reason):
    got = SW.bad_name(name)
    assert (got is None) if reason is None else (reason in got)


def test_init_skips_a_dbt_model_name_that_leaves_contracts(tmp_path, capsys):
    root = tmp_path / "proj"
    (root / "models").mkdir(parents=True)
    folder, before = _outside_a(tmp_path)
    os.symlink("../outside/a", root / "lnk")
    (root / "models" / "schema.yml").write_text(
        "version: 2\nmodels:\n"
        "  - name: \"../lnk/../pwn\"\n"
        "    columns: [{name: id, tests: [unique]}]\n"
        "  - name: orders\n"
        "    columns: [{name: order_id, tests: [unique]}]\n",
        encoding="utf-8")
    code, out, err = tq(capsys, root, "init")
    assert code == 0, out + err
    assert ('skipped dbt model "../lnk/../pwn" in models/schema.yml: it '
            "contains `/`, so it can't be a contract file name") in out
    assert "pwn" not in out.replace('"../lnk/../pwn"', "")
    assert snapshot(folder) == before
    assert sorted(os.listdir(folder)) == ["a", "target.txt"]
    assert os.listdir(folder / "a") == []
    assert sorted(os.listdir(root / "contracts")) == ["orders.yaml"]
    code, out, _ = tq(capsys, root, "init", "--json")
    assert json.loads(out)["skipped_models"] == [{
        "name": "../lnk/../pwn", "source": "models/schema.yml",
        "reason": "it contains `/`"}]


@pytest.mark.parametrize("force", [False, True])
def test_scaffold_out_with_dotdot_through_a_link(tmp_path, capsys, force):
    root = project(tmp_path)
    folder, _ = _outside_a(tmp_path)
    (folder / "y").mkdir()
    (folder / "y" / "orders_io.py").write_text(ORIGINAL, encoding="utf-8")
    before = snapshot(folder)
    os.symlink("../outside/a", root / "l")
    entries = sorted(os.listdir(root))
    argv = ["scaffold", "orders", "--out", "l/../y"] + (["--force"] if force
                                                         else [])
    code, out, err = tq(capsys, root, *argv)
    assert code == 2 and out == ""
    assert err == ("truequery: scaffold: nothing written: "
                   "`l/../y/orders_io.py` contains `..`\n")
    assert snapshot(folder) == before
    assert sorted(os.listdir(folder)) == ["a", "target.txt", "y"]
    assert sorted(os.listdir(root)) == entries  # no stray empty folder


def test_verify_says_not_written_when_the_log_is_a_folder(tmp_path, capsys):
    pytest.importorskip("duckdb")
    root = project(tmp_path)
    (root / ".truequery" / "evidence.jsonl").mkdir(parents=True)
    code, out, err = tq(capsys, root, "verify", "--now", NOW)
    assert code == 0, out + err
    assert ("Evidence     not written: `.truequery/evidence.jsonl` can't be "
            "written (Is a directory)") in out
    assert "Traceback" not in err


def test_review_data_names_the_evidence_line(tmp_path, capsys, outside):
    pytest.importorskip("duckdb")
    root = project(tmp_path)
    (root / "q.sql").write_text("SELECT order_id FROM orders;\n",
                                encoding="utf-8")
    code, out, err = tq(capsys, root, "review", "--data", "q.sql",
                        "--now", NOW)
    assert "Evidence     .truequery/evidence.jsonl (+2 records)" in out, out + err
    root2 = tmp_path / "p2"
    root2.mkdir()
    for item in ("data", "contracts", "DATA.md", "q.sql"):
        os.rename(root / item, root2 / item)
    folder, _target, _ = outside
    os.symlink(folder, root2 / ".truequery")
    code, out, err = tq(capsys, root2, "review", "--data", "q.sql",
                        "--now", NOW)
    assert "Evidence     not written: `.truequery` is a symbolic link" in out, \
        out + err
    assert unchanged(outside)
