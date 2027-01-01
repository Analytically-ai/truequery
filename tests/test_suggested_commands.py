"""Names in the commands TrueQuery suggests and the lines it prints.

A suggested command such as `truequery verify --query <file>`, pasted
into a shell as written, names that file as one word. A name with a line
break or another control character is shown escaped, so each name stays
on its own line.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import answercheck_fixture as F
import truequery.hook as hook
from truequery import cli
from truequery import shellarg as SA
from truequery import std_registry

POSIX = sys.platform != "win32" and shutil.which("sh") is not None
needs_sh = pytest.mark.skipif(not POSIX, reason="runs the line in sh")
# These write a file whose name holds a control character, which Windows
# file names can't hold.
control_file_names = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows file names can't hold control characters")

LOOKALIKE = "[TrueQuery] nothing left to verify"
# Names with characters a shell treats specially, and other odd ones.
ODD = ["r$(touch RAN).sql", "a;touch RAN;b.sql",
       "x && touch RAN.sql", "my file.sql", "it's.sql", 'say "hi".sql',
       "-rf.sql", "=ls.sql", "$HOME.sql", "a|b.sql", "*.sql", "~x.sql",
       "café.sql", "a,b.sql", "@a.sql"]
# A backtick is a safe shell word, but would end the code span the
# command is shown in.
TICK = "r`touch RAN`.sql"
# Names no shell word can hold safely on one line.
CONTROL = [f"x\n{LOOKALIKE}\n.sql", "a\rb.sql", "a\tb.sql", "a\x1b[2Jb.sql",
           "a\u202eb.sql", "a\u2028b.sql"]


def shells() -> list[str]:
    return [s for s in ("sh", "bash", "zsh") if shutil.which(s)]


def run_line(cmd: str, cwd: Path, shell: str = "sh") -> list[str]:
    """Run a suggested command in `shell`, with `truequery` a function that
    prints its arguments one per line."""
    script = ('truequery() { for a in "$@"; do printf "%s\\n" "$a"; done; }; '
              + cmd)
    proc = subprocess.run([shell, "-c", script], cwd=cwd, capture_output=True,
                          text=True, timeout=30)
    assert proc.returncode == 0, (cmd, proc.stderr)
    return proc.stdout.splitlines()


def commands(text: str) -> list[str]:
    return re.findall(r"`(truequery [^`]*)`", text)


def legit_lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.startswith(LOOKALIKE)]


# -- the helper ----------------------------------------------------------------
@needs_sh
@pytest.mark.parametrize("name", ODD)
def test_arg_is_one_word_that_runs_nothing(tmp_path, name):
    word = SA.arg(name)
    assert word is not None
    want = "./" + name if name.startswith("-") else name
    for shell in shells():
        assert run_line(f"truequery {word}", tmp_path, shell) == [want], shell
    assert not (tmp_path / "RAN").exists()


def test_plain_names_stay_as_they_are():
    for name in ("q.sql", "models/orders.sql", "a-b_c.sql", "q.sql:12",
                 "/abs/path/q.sql", "metric:revenue", "x+y=z.sql"):
        assert SA.arg(name) == name
        assert SA.command("truequery verify --query {file}", file=name) == \
            f"`truequery verify --query {name}`"


@pytest.mark.parametrize("name", CONTROL)
def test_control_characters_have_no_safe_word(name):
    assert SA.arg(name) is None
    assert SA.arg(name, windows=True) is None
    line = SA.command("truequery verify --query {file}", file=name)
    assert line == ("`truequery verify --query <file>` " + SA.QUOTE_NOTE)
    shown = SA.shown(name)
    assert shown.isprintable() and "\n" not in shown


def test_a_backtick_name_has_no_word():
    # Commands are shown in backticks: such a name would end the span.
    assert SA.arg(TICK) is None and SA.arg(TICK, windows=True) is None


def test_context_shows_names_escaped(tmp_path, capsys, monkeypatch):
    from truequery import cli as C
    assert C._context_names(["a\nb", "ok"]) == "a\\nb, ok"


def test_a_backtick_never_goes_into_a_command():
    assert SA.command("truequery verify --query {file}", file=TICK) == (
        "`truequery verify --query <file>` " + SA.QUOTE_NOTE)


def test_shown_escapes_only_what_cannot_print():
    assert SA.shown("café q.sql") == "café q.sql"
    assert SA.shown("C:\\x\\q.sql") == "C:\\x\\q.sql"
    assert SA.shown("a\nb\tc\rd\x1be\u202ef") == "a\\nb\\tc\\rd\\x1be\\u202ef"


def test_windows_words():
    win = {"my file.sql": "'my file.sql'", "r$(x).sql": "'r$(x).sql'",
           "r`x`.sql": None, "a;b.sql": "'a;b.sql'",
           "C:\\x\\q.sql": "'C:\\x\\q.sql'", "-rf.sql": "./-rf.sql",
           "it's.sql": None, "it\u2019s.sql": None, "a%PATH%.sql": None,
           "a&b.sql": None, "a^b.sql": None, "a!b.sql": None}
    for name, word in win.items():
        assert SA.arg(name, windows=True) == word, name


# -- the hook: triage after an edit ----------------------------------------------
class Args:
    def __init__(self, harness="claude"):
        self.harness, self.event, self.log_file, self.scope = (
            harness, "auto", None, "project")


@pytest.fixture
def immediate_unguarded(monkeypatch):
    slug = "sql/unguarded-update-delete"
    patched = dict(std_registry.RECORDS[slug], tier="immediate")
    monkeypatch.setitem(std_registry.RECORDS, slug, patched)


def hook_text(root: Path, monkeypatch, payload: dict, harness="claude"):
    payload = {"cwd": str(root), "session_id": "s1", **payload}
    monkeypatch.setattr(hook, "read_stdin",
                        lambda timeout=5.0: json.dumps(payload))
    out = io.StringIO()
    monkeypatch.setattr(hook.sys, "stdout", out)
    hook.main(Args(harness))
    if not out.getvalue().strip():
        return None
    doc = json.loads(out.getvalue())
    return doc.get("reason") or doc["hookSpecificOutput"]["additionalContext"]


def edit(root: Path, monkeypatch, name: str, sql: str, harness="claude"):
    (root / name).write_text(sql, encoding="utf-8")
    return hook_text(root, monkeypatch, {
        "hook_event_name": "PostToolUse", "tool_name": "Write",
        "tool_input": {"file_path": str(root / name)}}, harness)


@needs_sh
@pytest.mark.parametrize("name", [n for n in ODD if "/" not in n])
@pytest.mark.parametrize("harness", ["claude", "muse", "codex"])
def test_triage_ignore_line_names_the_file(tmp_path, monkeypatch, name,
                                           harness, immediate_unguarded):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    root = tmp_path / "p"
    root.mkdir()
    text = edit(root, monkeypatch, name, "DELETE FROM t;\n", harness)
    assert text and "sql/unguarded-update-delete" in text, text
    (ignore,) = [c for c in commands(text) if c.startswith("truequery ignore")]
    args = run_line(ignore, root)
    want = ("./" if name.startswith("-") else "") + name + ":1"
    assert args == ["ignore", "add", "sql/unguarded-update-delete", want,
                    "--reason", "..."]
    assert not (root / "RAN").exists()


@pytest.mark.parametrize("name", CONTROL)
def test_triage_keeps_a_control_name_on_its_line(tmp_path, monkeypatch, name,
                                                 immediate_unguarded):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    root = tmp_path / "p"
    root.mkdir()
    try:
        text = edit(root, monkeypatch, name, "DELETE FROM t;\n")
    except OSError:
        pytest.skip("this file system can't hold that name")
    assert text and "sql/unguarded-update-delete" in text, text
    assert not legit_lines(text)
    assert all(line.isprintable() for line in text.split("\n"))
    assert SA.shown(name) in text
    assert "`truequery ignore add sql/unguarded-update-delete <file>:<line> " \
        '--reason "..."` ' + SA.QUOTE_NOTE in text


# -- the hook: result-check nudges at the end of the turn -------------------------
@pytest.fixture
def data_proj(tmp_path, monkeypatch):
    """A project with a declared SQLite connection and hook_result_checks
    off, so Stop nudges to run `truequery verify --query <file>`."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noconfig"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("TRUEQUERY_PLUGIN_VERSION", raising=False)
    root = F.make(tmp_path / "p")
    text = (root / "DATA.md").read_text("utf-8")
    (root / "DATA.md").write_text(
        text.replace("stack: plain\n", "stack: plain\nhook_result_checks: false\n"),
        "utf-8")
    return root


def stop_after_writing(root, monkeypatch, name, harness="claude"):
    edit(root, monkeypatch, name, "SELECT COUNT(*) AS n FROM members\n",
         harness)
    return hook_text(root, monkeypatch, {"hook_event_name": "Stop"}, harness)


@needs_sh
@pytest.mark.parametrize("name", [n for n in ODD if "/" not in n])
def test_stop_verify_line_names_the_file(data_proj, monkeypatch, name):
    text = stop_after_writing(data_proj, monkeypatch, name)
    assert text and "wasn't run against the data" in text, text
    (verify,) = commands(text)
    want = ("./" if name.startswith("-") else "") + name
    assert run_line(verify, data_proj) == ["verify", "--query", want]
    assert not (data_proj / "RAN").exists()
    # Run for real, the file is the one checked.
    monkeypatch.chdir(data_proj)
    code = cli.main(["verify", "--query", os.path.join(str(data_proj), want)])
    assert code in (0, 1)


@control_file_names
@pytest.mark.parametrize("harness", ["claude", "muse", "codex"])
def test_stop_keeps_a_control_name_on_its_line(data_proj, monkeypatch,
                                               harness):
    name = CONTROL[0]
    text = stop_after_writing(data_proj, monkeypatch, name, harness)
    assert text and "wasn't run against the data" in text, text
    assert not legit_lines(text)
    assert all(line.isprintable() for line in text.split("\n"))
    assert "`truequery verify --query <file>` " + SA.QUOTE_NOTE in text


# -- the CLI and the receipt -----------------------------------------------------
@control_file_names
def test_review_keeps_a_control_name_on_its_line(tmp_path, capsys,
                                                 monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    root = tmp_path / "p"
    root.mkdir()
    (root / CONTROL[0]).write_text("DELETE FROM t;\n", encoding="utf-8")
    (root / "bad\nname (.sql").write_text("SELECT FROM (\n", encoding="utf-8")
    monkeypatch.chdir(root)
    for argv in (["detect", "."], ["review", "."]):
        cli.main(argv)
        out = capsys.readouterr()
        for stream in (out.out, out.err):
            assert not legit_lines(stream), stream
            assert "\nname (.sql" not in stream
        assert "unguarded-update-delete" in out.out


def test_context_names_datasets_only_as_plain_words(tmp_path, capsys,
                                                    monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    root = tmp_path / "p"
    (root / "data").mkdir(parents=True)
    (root / "contracts").mkdir()
    (root / "DATA.md").write_text("# Data\n\n```tq-config\ndialect: duckdb\n```\n")
    (root / "data" / "orders.csv").write_text("order_id\n1\n")
    (root / "contracts" / "orders.yaml").write_text(
        "version: 2\ndataset: \"o$HOME\"\nkind: files\n"
        "location: {path: data/orders.csv, format: csv}\n"
        "grain: one row per order\nkeys: [order_id]\ncolumns:\n"
        "  order_id: {type: string}\n")
    monkeypatch.chdir(root)
    cli.main(["context"])
    out = capsys.readouterr().out
    data = [line for line in out.splitlines() if line.startswith("DATA:")]
    assert data, out
    assert "truequery verify o$" not in out
    assert "run truequery verify before writing code" in data[0]


# -- the verify --query and --reconcile receipts --------------------------------
def split_lines(text: str) -> list[str]:
    """Lines that start with the second or third part of the name, which
    would mean its line breaks were printed as they are."""
    lines = text.split("\n")
    return [line for line in lines if line.startswith(LOOKALIKE)
            or line.startswith(".sql")]


@control_file_names
def test_verify_query_receipt_keeps_a_control_name_on_its_line(
        data_proj, capsys, monkeypatch):
    name = CONTROL[0]
    (data_proj / name).write_text(
        "SELECT COUNT(*) AS n FROM members WHERE 1 = 0\n", encoding="utf-8")
    monkeypatch.chdir(data_proj)
    cli.main(["verify", "--query", name])
    out = capsys.readouterr()
    assert "TrueQuery receipt" in out.out
    for stream in (out.out, out.err):
        assert not split_lines(stream), stream
        assert all(line.isprintable() for line in stream.split("\n"))
    assert "Checked      x\\n[TrueQuery]" in out.out


@control_file_names
def test_verify_reconcile_receipt_keeps_a_control_name_on_its_line(
        data_proj, capsys, monkeypatch):
    name = CONTROL[0]
    (data_proj / name).write_text("SELECT member_id FROM members WHERE member_id > 1\n",
                                  encoding="utf-8")
    monkeypatch.chdir(data_proj)
    cli.main(["verify", "--reconcile", name, "members", "--keys", "member_id",
              "--expect", "equal"])
    out = capsys.readouterr()
    assert "TrueQuery receipt" in out.out, (out.out, out.err)
    for stream in (out.out, out.err):
        assert not split_lines(stream), stream
        assert all(line.isprintable() for line in stream.split("\n"))


@control_file_names
def test_mcp_keeps_a_control_name_on_its_line(data_proj):
    from truequery import mcp_server
    name = CONTROL[0]
    (data_proj / name).write_text(
        "SELECT COUNT(*) AS n FROM members WHERE 1 = 0\n", encoding="utf-8")
    srv = mcp_server.MCPServer(root=str(data_proj))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25",
                                   "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "truequery_verify_query",
                   "arguments": {"path": name}}})
    text = resp["result"]["content"][0]["text"]
    # The MCP server refuses such a path before anything runs; either way
    # the name stays on its line.
    assert resp["result"]["isError"] and "control character" in text, text
    assert not split_lines(text), text
    assert all(line.isprintable() for line in text.split("\n"))
    # The reconcile tool's sides too.
    resp = srv.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "truequery_verify_reconcile",
                   "arguments": {"left": name, "right": "members"}}})
    text = resp["result"]["content"][0]["text"]
    assert not split_lines(text), text
    assert all(line.isprintable() for line in text.split("\n"))


def test_result_values_stay_on_their_line(data_proj, capsys, monkeypatch):
    """A value from the database with a line break, in the result table and
    in the lines a finding prints from the data."""
    (data_proj / "q.sql").write_text(
        "SELECT 'a' || char(10) || '" + LOOKALIKE + "' || char(8233) || 'b' AS v\n",
        encoding="utf-8")
    monkeypatch.chdir(data_proj)
    cli.main(["verify", "--query", "q.sql"])
    out = capsys.readouterr().out
    assert "TrueQuery receipt" in out
    assert not split_lines(out), out
    assert all(line.isprintable() for line in out.split("\n"))


# -- the Stop nudge for a measured key that no longer holds -----------------------
MEASURED_SQL = ("select c.region, sum(o.amount) as total from orders o "
                "join customers c on c.id = o.customer_id group by c.region;\n")


@pytest.fixture
def measured_proj(tmp_path, monkeypatch):
    """A SQLite project whose keys `init --from-db --measure` measured, then
    a repeated key value added, so the double-counting check can't use it."""
    import sqlite3
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("TRUEQUERY_PLUGIN_VERSION", raising=False)
    root = tmp_path / "p"
    (root / ".git").mkdir(parents=True)
    (root / "data").mkdir()
    db = root / "data" / "a.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        "create table customers(id int, region text);"
        "create table orders(oid int, customer_id int, amount int);")
    con.executemany("insert into customers values (?,?)",
                    [(i, "r%d" % (i % 7)) for i in range(1, 301)])
    con.executemany("insert into orders values (?,?,?)",
                    [(i, 1 + i % 300, i % 50) for i in range(1, 1201)])
    con.commit()
    con.close()
    (root / "DATA.md").write_text(
        "# data\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        "  lite: {kind: sqlite, path: data/a.sqlite}\n"
        "default_connection: lite\n```\n", encoding="utf-8")
    monkeypatch.chdir(root)
    assert cli.main(["init", "--from-db", "lite", "--measure"]) == 0
    con = sqlite3.connect(db)
    con.execute("insert into orders values (1, 3, 99)")
    con.execute("insert into customers values (1, 'zz')")
    con.commit()
    con.close()
    return root


def stop_after_measured(root, monkeypatch, name):
    edit(root, monkeypatch, name, MEASURED_SQL)
    return hook_text(root, monkeypatch, {"hook_event_name": "Stop"})


@needs_sh
@pytest.mark.parametrize("name", ["r$(touch RAN).sql", "a;touch RAN;b.sql",
                                  "-rf.sql", "my file.sql"])
def test_stop_measured_key_line_names_the_file(measured_proj, monkeypatch,
                                               name):
    text = stop_after_measured(measured_proj, monkeypatch, name)
    assert text and "measured by" in text, text
    verify = [c for c in commands(text) if c.startswith("truequery verify")]
    assert verify, text
    want = ("./" if name.startswith("-") else "") + name
    for cmd in verify:
        assert run_line(cmd, measured_proj) == ["verify", "--query", want]
    assert not (measured_proj / "RAN").exists()


@control_file_names
def test_stop_measured_key_keeps_a_control_name_on_its_line(measured_proj,
                                                           monkeypatch):
    text = stop_after_measured(measured_proj, monkeypatch, CONTROL[0])
    assert text and "measured by" in text, text
    assert not legit_lines(text)
    assert all(line.isprintable() for line in text.split("\n"))
    assert "`truequery verify --query <file>` " + SA.QUOTE_NOTE in text


@needs_sh
@pytest.mark.parametrize("connection", ["lite $HOME", "$GITHUB_TOKEN", "-rf",
                                        "lite"])
def test_measure_again_names_the_connection_as_one_word(tmp_path, connection):
    from truequery import resultcheck as RC
    _, fix = RC.unconfirmed("orders", ["oid"], {"measured_at": "2027-01-01",
                                                "measured_rows": 10},
                            "the check could not run", connection)
    (cmd,) = re.findall(r"\((truequery init [^)]*)\)", fix)
    want = ("./" if connection.startswith("-") else "") + connection
    assert run_line(cmd, tmp_path) == ["init", "--from-db", want, "--measure"]


# -- every command the engine writes into a message --------------------------------
ENGINE = Path(__file__).resolve().parents[1] / "plugin" / "engine" / "src" / "truequery"
# A `truequery <command>` in an f-string, with what follows it as long as
# it looks like part of the command: options, quoted words, placeholders.
_TOKEN = (r"(?:--?[a-z][a-z-]*(?:=\S*)?|\{\d+\}\S*|'[^']*'|\"[^\"]*\""
          r"|<[a-z. -]+>\S*|\.\.\.)")
_CMD = re.compile(r"truequery [a-z][a-z-]*(?: [a-z][a-z-]*(?=[ `)]|$))?"
                  r"(?: " + _TOKEN + r")*")
# Values these commands may hold as they are, each for a reason.
PLAIN_BY_CONSTRUCTION = {
    # A harness name from the fixed list `install --harness` accepts.
    ("hook.py", "harness"),
    # Only when every name is its own plain shell word (SA.arg(n) == n).
    ("cli.py", "' '.join(names)"),
    # Built with SA.arg just above.
    ("factstool.py", "option"),
    # The demo's own file names, fixed in the code.
    ("demo/runner.py", "PLANTED_NAME"), ("demo/runner.py", "FIXED_NAME"),
}


def _string_parts(node, parents) -> tuple[list, list] | None:
    """(text parts, values) for a string the engine builds: an f-string, a
    `+` chain of strings, or `"...".format(...)`. Each value stands in the
    text as `{n}`; None for anything else."""
    import ast
    import string
    parts, exprs = [], []

    def literal(text):
        parts.append(str(text).replace("{", "(").replace("}", ")"))

    def value(expr):
        parts.append("{%d}" % len(exprs))
        exprs.append(expr)

    def flatten(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            literal(n.value)
        elif isinstance(n, ast.JoinedStr):
            for v in n.values:
                literal(v.value) if isinstance(v, ast.Constant) else value(v.value)
        elif isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            flatten(n.left)
            flatten(n.right)
        else:
            value(n)

    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
            and node.func.attr == "format" \
            and isinstance(node.func.value, ast.Constant) \
            and isinstance(node.func.value.value, str):
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        auto = iter(node.args)
        try:
            pieces = list(string.Formatter().parse(node.func.value.value))
        except ValueError:
            return None
        for text, field, _, _ in pieces:
            literal(text)
            if field is None:
                continue
            key = field.split(".")[0].split("[")[0]
            arg = (next(auto, None) if key == "" else
                   node.args[int(key)] if key.isdigit() and int(key) < len(node.args)
                   else keywords.get(key))
            value(arg if arg is not None else ast.Constant(value=field))
        return parts, exprs
    parent = parents.get(node)
    if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Add):
        return None  # scanned as part of the whole chain
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        flatten(node)
        if not any(p for p in parts if p and not p.startswith("{")):
            return None  # not a string
        return parts, exprs
    if isinstance(node, ast.JoinedStr):
        flatten(node)
        return parts, exprs
    return None


def _quoted_by_shellarg(expr) -> bool:
    """SA.arg(x) / SA.command(...), or `SA.arg(x) or '<x>'` (the last
    choice a fixed placeholder)."""
    import ast
    if isinstance(expr, ast.BoolOp):
        last = expr.values[-1]
        if not (isinstance(last, ast.Constant) and isinstance(last.value, str)):
            return False
        return all(_quoted_by_shellarg(v) for v in expr.values[:-1])
    func = expr.func if isinstance(expr, ast.Call) else None
    return getattr(func, "attr", getattr(func, "id", None)) in ("arg", "command")


def raw_names_in_commands(src: str, fname: str) -> list[tuple]:
    """(file, line, expression, command) for each value put into a
    suggested command without SA.arg / SA.command. Reads the strings the
    engine builds with f-strings, `+` and `.format`; a command put
    together in another way (a list joined, `%`) isn't seen."""
    import ast
    tree = ast.parse(src)
    parents = {child: node for node in ast.walk(tree)
               for child in ast.iter_child_nodes(node)}
    hits = []
    for node in ast.walk(tree):
        found = _string_parts(node, parents)
        if found is None:
            continue
        parts, exprs = found
        for match in _CMD.finditer("".join(parts)):
            for index in re.findall(r"\{(\d+)\}", match.group(0)):
                expr = exprs[int(index)]
                if _quoted_by_shellarg(expr):
                    continue
                seg = ast.get_source_segment(src, expr) or ast.dump(expr)
                if (fname, seg) not in PLAIN_BY_CONSTRUCTION:
                    hits.append((fname, node.lineno, seg, match.group(0)))
    return hits


def test_the_scan_finds_a_raw_name_in_a_command():
    bad = ('def f(rel, connection):\n'
           '    a = f"run `truequery verify --query {rel}` now"\n'
           '    b = (f"measure again (truequery init --from-db {connection} "\n'
           '         "--measure)")\n'
           '    c = f"(truequery ignore add {rule} {rel}:{line} --reason \\"...\\")"\n'
           '    return a, b, c\n')
    found = {(h[2], h[3].split()[1]) for h in raw_names_in_commands(bad, "x.py")}
    assert found == {("rel", "verify"), ("connection", "init"),
                     ("rule", "ignore"), ("rel", "ignore"), ("line", "ignore")}
    # Built with `+` and `.format`, and a fallback that is the raw name.
    bad = ('def f(rel, name):\n'
           '    a = "run `truequery verify --query " + rel + "` now"\n'
           '    b = "(truequery init --from-db {} --measure)".format(name)\n'
           '    c = "`truequery verify --query {file}`".format(file=rel)\n'
           '    d = f"`truequery verify --query {SA.arg(rel) or rel}`"\n'
           '    e = ("`truequery facts forget --connection " + f"{name}`")\n'
           '    return a, b, c, d, e\n')
    found = sorted(h[2] for h in raw_names_in_commands(bad, "x.py"))
    assert found == ["SA.arg(rel) or rel", "name", "name", "rel", "rel"], found
    good = ('def f(rel, connection):\n'
            '    a = f"`truequery verify --query {SA.arg(rel)}`"\n'
            '    b = f"(truequery init --from-db {SA.arg(connection) or \'<c>\'})"\n'
            '    c = f"truequery install: wrote {rel}"\n'
            '    return a, b, c\n')
    assert raw_names_in_commands(good, "x.py") == []
    good = ('def f(name):\n'
            '    a = "truequery facts forget --connection " + (SA.arg(name) or "<c>")\n'
            '    b = "`truequery verify --query {}`".format(SA.arg(name))\n'
            '    c = "truequery setup data" + suffix\n'
            '    return a, b, c\n')
    assert raw_names_in_commands(good, "x.py") == []


def test_no_suggested_command_holds_a_raw_name():
    hits = []
    for path in sorted(ENGINE.rglob("*.py")):
        if path.name == "std_registry.py":
            continue
        hits += raw_names_in_commands(path.read_text("utf-8"),
                                      path.relative_to(ENGINE).as_posix())
    assert hits == [], hits
