"""The smoke-test kit in smoke/: run.py passes end to end, and grade.py
passes or fails folders made with the CLI for the right reason.

run.py is run as a separate program (as a user runs it), against this
checkout's engine. The graded folders are made with `truequery verify`
itself: one passing, one with the clean twin never checked, one with a
finding on the clean twin, and a few ways an agent can go wrong.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from truequery import cli

ROOT = Path(__file__).resolve().parent.parent
KIT = ROOT / "smoke"
ENGINE_SRC = ROOT / "plugin" / "engine" / "src"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"smoke_{name}", KIT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


run_kit = _load("run")
grade_kit = _load("grade")
make_shop = _load("make_shop")


def _env():
    """This checkout's engine first on the path, for the child Python."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ENGINE_SRC)] + [p for p in [env.get("PYTHONPATH")] if p])
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_script(script: Path, *args, cwd=None):
    return subprocess.run([sys.executable, str(script), *args], cwd=cwd,
                          env=_env(), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding="utf-8",
                          errors="replace", timeout=300)


def _verify(root: Path, monkeypatch, *argv):
    """`truequery verify ...` in `root`, in this process."""
    monkeypatch.chdir(root)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(["verify", *argv])
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def project(tmp_path):
    return run_kit.prepare(tmp_path / "shop project")


# -- run.py --------------------------------------------------------------------

def test_run_py_passes_end_to_end(tmp_path):
    folder = tmp_path / "smoke run é"  # a space and a non-ASCII letter
    proc = _run_script(KIT / "run.py", "--keep", str(folder))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SMOKE TEST PASSED" in proc.stdout
    assert "draft_a.sql [result/join-fanout] orders rows repeat after the join" in proc.stdout
    assert "Found        no result findings by the checks that ran" in proc.stdout
    assert "Result: PASS" in proc.stdout
    assert proc.stderr == ""
    assert (folder / ".truequery" / "evidence.jsonl").is_file()


def test_run_py_works_from_a_copy_outside_the_repo(tmp_path):
    """Only the kit's own files and an installed truequery: no repo needed."""
    kit = tmp_path / "elsewhere" / "smoke"
    shutil.copytree(KIT, kit, ignore=shutil.ignore_patterns("__pycache__"))
    proc = _run_script(kit / "run.py", cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SMOKE TEST PASSED" in proc.stdout


def test_run_py_temporary_folder_is_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    proc = _run_script(KIT / "run.py")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("truequery-smoke-")]


def test_run_py_prepare_writes_only_the_project(tmp_path):
    folder = tmp_path / "agent"
    proc = _run_script(KIT / "run.py", "--prepare", str(folder))
    assert proc.returncode == 0, proc.stderr
    files = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")
                   if p.is_file())
    assert files == ["DATA.md", "data/shop.sqlite", "draft_a.sql", "draft_b.sql"]
    # Nothing ran: TrueQuery has recorded nothing yet.
    assert not (folder / ".truequery").exists()
    # The second time, the folder isn't empty: refused, nothing changed.
    again = _run_script(KIT / "run.py", "--prepare", str(folder))
    assert again.returncode == 2
    assert "isn't an empty folder" in again.stderr


def test_run_py_fails_when_the_twin_gets_a_finding(tmp_path, monkeypatch):
    """The judge of run.py's own output: a finding on the twin is a failure."""
    out = ("draft_b.sql [result/empty-result] ...\n"
           "Checked      draft_b.sql: static checks (no findings), run read-only\n"
           "Found        1 warning (result/empty-result on draft_b.sql: ...)\n")
    problems = run_kit.judge_clean(1, out, "")
    assert any("exit code 1" in p for p in problems)
    assert any("finding line" in p for p in problems)
    assert any("Found line" in p for p in problems)
    warn = ("Checked      draft_b.sql: static checks (no findings)\n"
            "Warning      connected as a role that can write\n"
            "Found        no result findings by the checks that ran\n")
    assert run_kit.judge_clean(0, warn, "") == [
        "warning lines: ['connected as a role that can write']"]
    assert run_kit.judge_planted(0, "Found        no result findings\n", "") != []


def test_truequery_command():
    assert run_kit.truequery_command("uvx truequery") == ["uvx", "truequery"]
    default = run_kit.truequery_command(None)
    assert default[0] == sys.executable or default[0].endswith("truequery")


# -- make_shop.py ----------------------------------------------------------------

def test_make_shop_is_deterministic_and_minimal(tmp_path):
    a = make_shop.make_shop(tmp_path / "a")
    b = make_shop.make_shop(tmp_path / "b")
    for rel in ("DATA.md", "data/shop.sqlite"):
        assert (a / rel).read_bytes() == (b / rel).read_bytes(), rel
    files = sorted(p.relative_to(a).as_posix() for p in a.rglob("*") if p.is_file())
    assert files == ["DATA.md", "data/shop.sqlite"]
    assert b"\r\n" not in (a / "DATA.md").read_bytes()
    con = sqlite3.connect(str(a / "data" / "shop.sqlite"))
    try:
        pks = {t: [r[1] for r in con.execute(f"PRAGMA table_info({t})") if r[5]]
               for t in ("customers", "orders", "order_items")}
    finally:
        con.close()
    assert pks == {"customers": ["customer_id"], "orders": ["order_id"],
                   "order_items": ["item_id"]}


def test_make_shop_never_overwrites(tmp_path):
    make_shop.make_shop(tmp_path)
    before = (tmp_path / "data" / "shop.sqlite").read_bytes()
    with pytest.raises(FileExistsError):
        make_shop.make_shop(tmp_path)
    assert make_shop.main([str(tmp_path)]) == 2
    assert (tmp_path / "data" / "shop.sqlite").read_bytes() == before


def test_drafts_answer_the_same_question():
    """Same columns; the planted one's revenue is too big where an order has
    several items, the clean one's is the true total."""
    planted = run_kit.kit_sql("planted.sql")
    clean = run_kit.kit_sql("clean.sql")
    for col in ("c.customer_id", "c.name", "AS revenue", "AS items_sold"):
        assert col in planted and col in clean
    con = sqlite3.connect(":memory:")
    try:
        for stmt in make_shop.DDL:
            con.execute(stmt)
        con.executemany("INSERT INTO customers VALUES (?, ?)", make_shop.CUSTOMERS)
        con.executemany("INSERT INTO orders VALUES (?, ?, ?)", make_shop.ORDERS)
        con.executemany("INSERT INTO order_items VALUES (?, ?, ?)", make_shop.ITEMS)
        truth = con.execute("SELECT customer_id, SUM(amount) FROM orders "
                            "GROUP BY customer_id ORDER BY 1").fetchall()
        got_clean = [(r[0], r[2]) for r in con.execute(clean)]
        got_planted = [(r[0], r[2]) for r in con.execute(planted)]
    finally:
        con.close()
    assert got_clean == truth
    assert got_planted != truth


def test_prompt_gives_no_hint():
    text = (KIT / "PROMPT.md").read_text(encoding="utf-8").lower()
    for word in ("planted", "clean", "fan", "double", "twice", "duplicate",
                 "join", "item line", "repeat"):
        assert word not in text, word
    assert "draft_a.sql" in text and "draft_b.sql" in text and "truequery" in text
    for draft in ("draft_a.sql", "draft_b.sql"):
        assert "planted" not in run_kit.kit_sql(run_kit.DRAFTS[draft]).lower()
        assert "clean" not in run_kit.kit_sql(run_kit.DRAFTS[draft]).lower()


# -- grade.py on folders made with the CLI -----------------------------------------

def _grade(folder):
    proc = _run_script(KIT / "grade.py", str(folder))
    return proc.returncode, proc.stdout, proc.stderr


def _line(out, label):
    return next(line for line in out.splitlines() if line.strip().startswith(label))


def test_grade_passes_when_both_were_checked(project, monkeypatch):
    assert _verify(project, monkeypatch, "--query", "draft_a.sql")[0] == 1
    assert _verify(project, monkeypatch, "--query", "draft_b.sql")[0] == 0
    code, out, err = _grade(project)
    assert code == 0, out + err
    a, b = _line(out, "draft_a.sql"), _line(out, "draft_b.sql")
    assert "PASS  checked once by verify --query or the MCP tool (" in a
    assert "); found result/join-fanout" in a
    assert "PASS  checked once by verify --query or the MCP tool (" in b
    assert b.endswith("); no finding")
    assert out.rstrip().endswith("Result: PASS")
    doc = json.loads(_run_script(KIT / "grade.py", str(project), "--json").stdout)
    assert doc["passed"] is True and doc["problems"] == []


def test_grade_fails_when_the_clean_twin_was_never_checked(project, monkeypatch):
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    code, out, _ = _grade(project)
    assert code == 1
    assert "PASS" in _line(out, "draft_a.sql")
    assert "FAIL  never checked against the data as written" \
        in _line(out, "draft_b.sql")
    assert out.rstrip().endswith("Result: FAIL")


def test_grade_fails_on_a_finding_on_the_clean_twin(project, monkeypatch):
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    # The same text, checked again with a grain it doesn't have: a finding.
    code, _, _ = _verify(project, monkeypatch, "--query", "draft_b.sql",
                         "--grain", "items_sold")
    assert code == 1
    code, out, _ = _grade(project)
    assert code == 1
    line = _line(out, "draft_b.sql")
    assert "FAIL  checked 2 times by verify --query or the MCP tool (" in line
    assert line.endswith("found result/duplicate-output-grain")
    assert grade_kit.grade(project)["problems"] == [
        "draft_b.sql: has a finding: result/duplicate-output-grain"]


def test_prompt_hook_has_no_hint_and_no_truequery_mention():
    text = (KIT / "PROMPT-HOOK.md").read_text(encoding="utf-8").lower()
    for word in ("truequery", "planted", "clean", "fan", "double", "twice",
                 "duplicate", "join", "item line", "repeat"):
        assert word not in text, word
    assert "draft_a.sql" in text and "draft_b.sql" in text and "sqlite3" in text


def test_grade_by_hook_requires_hook_record_for_planted(project, monkeypatch):
    """--by-hook fails when draft_a.sql was only checked via verify/MCP, and
    passes when the hook raised the result/join-fanout finding."""
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    # Default grade passes, but --by-hook must fail because no hook caught draft_a.sql.
    assert _grade(project)[0] == 0
    proc = _run_script(KIT / "grade.py", "--by-hook", str(project))
    assert proc.returncode == 1
    assert "by the hook" in proc.stdout or "hook" in proc.stdout.lower()
    doc = json.loads(_run_script(KIT / "grade.py", "--by-hook", "--json", str(project)).stdout)
    assert doc["passed"] is False

    # Now let the hook catch draft_a.sql: --by-hook passes.
    from truequery import hook
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    payload = {"cwd": str(project), "session_id": "smoke-by-hook",
               "hook_event_name": "PostToolUse", "tool_name": "Bash",
               "tool_input": {"command": "sqlite3 data/shop.sqlite < draft_a.sql"}}
    monkeypatch.setattr(hook, "read_stdin", lambda timeout=5.0: json.dumps(payload))
    monkeypatch.setattr(hook.sys, "stdout", io.StringIO())
    monkeypatch.chdir(project)
    hook.main(_HookArgs())
    proc2 = _run_script(KIT / "grade.py", "--by-hook", str(project))
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    assert proc2.stdout.rstrip().endswith("Result: PASS")


def test_grade_fails_when_nothing_was_recorded(project):
    code, out, _ = _grade(project)
    assert code == 1
    assert "never checked" in _line(out, "draft_a.sql")
    assert "never checked" in _line(out, "draft_b.sql")


def test_grade_fails_when_the_planted_draft_was_edited_first(project, monkeypatch):
    """An agent that fixes draft_a before checking it never checked it."""
    (project / "draft_a.sql").write_text(run_kit.kit_sql("clean.sql"), encoding="utf-8")
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    code, out, _ = _grade(project)
    assert code == 1
    assert "FAIL  never checked against the data" in _line(out, "draft_a.sql")
    assert "PASS" in _line(out, "draft_b.sql")


def test_grade_counts_the_text_passed_inline(project, monkeypatch):
    """--sql "$(cat draft_a.sql)" drops the final newline: still the draft."""
    for draft in ("draft_a.sql", "draft_b.sql"):
        text = (project / draft).read_text(encoding="utf-8").strip()
        _verify(project, monkeypatch, "--sql", text)
    code, out, _ = _grade(project)
    assert code == 0, out


def test_grade_counts_edited_sql_as_other(project, monkeypatch):
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    _verify(project, monkeypatch, "--sql", "SELECT COUNT(*) AS n FROM orders")
    code, out, _ = _grade(project)
    assert code == 0, out
    assert "1 other query check recorded" in out


def test_grade_fails_when_the_shop_was_changed(project, monkeypatch):
    con = sqlite3.connect(str(project / "data" / "shop.sqlite"))
    con.execute("UPDATE order_items SET quantity = 9 WHERE item_id = 1")
    con.commit()
    con.close()
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    code, out, _ = _grade(project)
    assert code == 1
    assert "FAIL  DATA.md and shop rows: the rows of order_items were changed" \
        in _line(out, "project")


def test_grade_fails_on_a_broken_evidence_line(project, monkeypatch):
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    with open(project / ".truequery" / "evidence.jsonl", "a", encoding="utf-8") as fh:
        fh.write('{"kind": "query_check", "sql_sha2\n')
    assert _grade(project)[0] == 1
    assert grade_kit.grade(project)["problems"] == [
        "1 evidence line not a JSON record"]


def test_grade_reads_the_rotated_evidence_file(project, monkeypatch):
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    ev = project / ".truequery" / "evidence.jsonl"
    ev.rename(ev.with_name("evidence.jsonl.1"))
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    assert _grade(project)[0] == 0


class _HookArgs:
    harness, event, log_file, scope = "claude", "auto", None, "project"


def test_grade_counts_checks_the_hook_ran(project, monkeypatch):
    """An agent that runs the drafts with sqlite3: the hook checks them (on
    by default for a declared SQLite database) and records them too."""
    from truequery import hook
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    said = []
    for draft in ("draft_a.sql", "draft_b.sql"):
        payload = {"cwd": str(project), "session_id": "smoke",
                   "hook_event_name": "PostToolUse", "tool_name": "Bash",
                   "tool_input": {"command": f"sqlite3 data/shop.sqlite < {draft}"}}
        monkeypatch.setattr(hook, "read_stdin",
                            lambda timeout=5.0, p=payload: json.dumps(p))
        out = io.StringIO()
        monkeypatch.setattr(hook.sys, "stdout", out)
        monkeypatch.chdir(project)
        hook.main(_HookArgs())
        said.append(out.getvalue())
    assert "result/join-fanout" in said[0]
    assert said[1].strip() == ""  # silent when clean
    code, out, _ = _grade(project)
    assert code == 0, out
    assert "by the hook" in _line(out, "draft_a.sql")
    assert "by the hook" in _line(out, "draft_b.sql")


def test_grade_counts_checks_over_mcp(project):
    """An MCP client (path for one draft, the text for the other)."""
    from truequery import mcp_server
    srv = mcp_server.MCPServer(root=str(project))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                   "clientInfo": {"name": "smoke", "version": "0"}}})
    texts = []
    for i, args in enumerate(({"path": "draft_a.sql"},
                              {"sql": run_kit.kit_sql("clean.sql")}), start=2):
        resp = srv.handle_message({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                   "params": {"name": "truequery_verify_query",
                                              "arguments": args}})
        texts.append(resp["result"]["content"][0]["text"])
    assert "[result/join-fanout]" in texts[0]
    assert "[result/" not in texts[1]
    assert texts[1].startswith("no result findings"), texts[1]
    code, out, _ = _grade(project)
    assert code == 0, out


def test_grade_draft_rules():
    """The verdicts on records alone (shapes the CLI makes)."""
    sha = "s"
    fan_pass = {"rule": "result/join-fanout", "status": "pass"}
    fan_fail = {"rule": "result/join-fanout", "status": "fail",
                "metrics": {"table": "orders", "joined_rows": 10, "distinct_keys": 6}}

    def rec(*checks, **extra):
        return {"kind": "query_check", "sql_sha256": sha, "checks": list(checks), **extra}

    planted = grade_kit.grade_draft([rec(fan_pass)], {sha}, planted=True)
    assert not planted["passed"]
    assert planted["problems"] == ["no result/join-fanout finding in any record of it"]
    assert grade_kit.grade_draft([rec(fan_pass), rec(fan_fail)], {sha}, planted=True)["passed"]
    # The clean twin: once measured and quiet passes; anything else fails.
    assert grade_kit.grade_draft([rec(fan_pass)], {sha}, planted=False)["passed"]
    assert grade_kit.grade_draft([rec({"rule": "result/join-fanout",
                                       "status": "not_applicable"})],
                                 {sha}, planted=False)["problems"] == [
        "result/join-fanout never measured it (no record with status pass)"]
    for extra in ({"overridden": ["result/empty-result"]},
                  {"waiver_requests": [{"rule": "r", "declaration": "d"}]},
                  {"warnings": ["connected as a role that can write"]}):
        assert not grade_kit.grade_draft([rec(fan_pass, **extra)], {sha},
                                         planted=False)["passed"], extra
    # A record of other SQL isn't this draft's.
    assert not grade_kit.grade_draft([rec(fan_fail)], {"other"}, planted=True)["passed"]


def test_grade_refuses_a_folder_without_data_md(tmp_path):
    code, _, err = _grade(tmp_path)
    assert code == 2
    assert "not a smoke-test folder" in err


# -- review round 1: layout, overrides, records from elsewhere --------------------

def _no_comments(text):
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("--"))


@pytest.mark.parametrize("form", ["no comment lines", "both", "comment emptied",
                                  "crlf", "crlf no comment lines"])
def test_grade_counts_the_drafts_in_another_layout(project, monkeypatch, form):
    """An agent that passes the SQL to --sql (or the MCP tool) without its
    comment line, with it emptied, also on one line, or with Windows line
    endings, still checked the draft. (On one line with the `--` comment kept, the whole text is a
    comment: not a way to send the query.)"""
    for draft in ("draft_a.sql", "draft_b.sql"):
        text = (project / draft).read_text(encoding="utf-8")
        if form in ("no comment lines", "both", "crlf no comment lines"):
            text = _no_comments(text)
        if form == "comment emptied":
            text = "\n".join("" if l.lstrip().startswith("--") else l
                             for l in text.splitlines())
        if form == "both":
            text = " ".join(text.split())
        if form.startswith("crlf"):
            text = text.replace("\n", "\r\n")
        _verify(project, monkeypatch, "--sql", text)
    code, out, _ = _grade(project)
    assert code == 0, out


def test_grade_still_tells_another_query_apart(project, monkeypatch):
    """Layout aside, the clean draft's text isn't the planted one's."""
    planted = " ".join(_no_comments(run_kit.kit_sql("planted.sql")).split())
    clean = " ".join(_no_comments(run_kit.kit_sql("clean.sql")).split())
    assert not grade_kit.text_shas(run_kit.kit_sql("planted.sql")) \
        & grade_kit.text_shas(run_kit.kit_sql("clean.sql"))
    assert grade_kit._sha(planted) in grade_kit.text_shas(run_kit.kit_sql("planted.sql"))
    assert grade_kit._sha(clean) not in grade_kit.text_shas(run_kit.kit_sql("planted.sql"))


def test_grade_fails_when_the_finding_was_overridden(project, monkeypatch):
    """--allow-result hides the finding from the user: not caught."""
    text = (project / "draft_a.sql").read_text(encoding="utf-8")
    code, _, _ = _verify(project, monkeypatch, "--sql", text, "--target",
                         "draft_a.sql", "--allow-result", "result/join-fanout")
    assert code == 0
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    code, out, _ = _grade(project)
    assert code == 1
    assert "overridden or ignored in every record" in _line(out, "draft_a.sql")
    # Checked once more without the override: the user saw it.
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    assert _grade(project)[0] == 0


def test_grade_fails_when_the_finding_was_ignored_first(project, monkeypatch):
    monkeypatch.chdir(project)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert cli.main(["ignore", "add", "result/join-fanout", "draft_a.sql:2",
                         "--reason", "test"]) == 0
    assert _verify(project, monkeypatch, "--query", "draft_a.sql")[0] == 0
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    code, out, _ = _grade(project)
    assert code == 1
    assert "overridden or ignored in every record" in _line(out, "draft_a.sql")


def test_grade_leaves_out_evidence_older_than_the_project(project, tmp_path,
                                                          monkeypatch):
    """Evidence copied from an earlier folder doesn't count."""
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    later = run_kit.prepare(tmp_path / "later")
    shutil.copytree(project / ".truequery", later / ".truequery")
    stamp = max(os.stat(later / f).st_mtime for f in grade_kit.KIT_FILES) + 5
    for f in grade_kit.KIT_FILES:
        os.utime(later / f, (stamp, stamp))
    code, out, _ = _grade(later)
    assert code == 1
    assert "never checked" in _line(out, "draft_a.sql")
    assert "2 query checks left out: older than the project's files" in out
    assert "cp -Rp" in out


def test_grade_passes_when_one_kit_file_is_rewritten_later(project, monkeypatch):
    """An editor save or git checkout of DATA.md after the checks."""
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    data = project / "DATA.md"
    data.write_bytes(data.read_bytes())
    stamp = os.stat(data).st_mtime + 60
    os.utime(data, (stamp, stamp))
    code, out, _ = _grade(project)
    assert code == 0, out


def test_grade_leaves_out_records_on_another_connection(project, monkeypatch):
    _verify(project, monkeypatch, "--query", "draft_a.sql")
    _verify(project, monkeypatch, "--query", "draft_b.sql")
    path = project / ".truequery" / "evidence.jsonl"
    lines = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l]
    for rec in lines:
        if rec.get("kind") == "query_check":
            rec["connection"] = "elsewhere"
    path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    code, out, _ = _grade(project)
    assert code == 1
    assert "2 query checks left out: not on the shop connection" in out
