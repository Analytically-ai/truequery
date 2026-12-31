"""The engine reads a project's files only when they are regular files,
and only up to a size: a name that is a pipe or a device (a link to
`/dev/zero`, say) never makes a hook event, `review` or `verify` wait or
grow without end."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from truequery import projectread as PR

POSIX = hasattr(os, "mkfifo") and os.path.exists("/dev/zero")
needs_posix = pytest.mark.skipif(not POSIX, reason="pipes and /dev/zero")

RUN = ("import sys; from truequery.cli import main; "
       "sys.exit(main(sys.argv[1:]))")
DATA_MD = "# Data\n\n```tq-config\nstack: plain\n```\n"


def truequery(cwd: Path, *args: str, stdin: str = "", timeout: int = 20):
    env = {**os.environ, "XDG_CONFIG_HOME": str(cwd.parent / "cfg"),
           "XDG_CACHE_HOME": str(cwd.parent / "cache")}
    env.pop("TRUEQUERY_PLUGIN_VERSION", None)
    try:
        return subprocess.run([sys.executable, "-c", RUN, *args], cwd=cwd,
                              input=stdin, capture_output=True, text=True,
                              env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        pytest.fail(f"truequery {' '.join(args)} was still waiting after "
                    f"{timeout} s")


def odd(path: Path, kind: str) -> None:
    if kind == "fifo":
        os.mkfifo(path)
    else:
        os.symlink("/dev/zero", path)


# -- the helper ----------------------------------------------------------------
def test_read_text_reads_like_open(tmp_path):
    path = tmp_path / "a.sql"
    path.write_bytes(b"SELECT 1;\r\nSELECT 2;\rSELECT 3;\n\xc3\xa9")
    with open(path, encoding="utf-8") as handle:
        want = handle.read()
    assert PR.read_text(str(path)) == want
    with PR.open_text(str(path)) as handle:
        assert handle.read() == want
    assert PR.read_bytes(str(path)) == path.read_bytes()


def test_head_reads_only_the_start(tmp_path):
    path = tmp_path / "big.sql"
    path.write_bytes(b"x" * 9 + "é".encode() + b"y" * 100)
    assert PR.read_text(str(path), head=10) == "x" * 9  # é cut: dropped
    assert PR.read_text(str(path), head=11) == "x" * 9 + "é"


def test_over_the_limit_is_refused(tmp_path):
    path = tmp_path / "big.sql"
    path.write_bytes(b"x" * 101)
    with pytest.raises(PR.TooLarge):
        PR.read_text(str(path), limit=100)
    assert PR.read_text(str(path), limit=101) == "x" * 101
    assert isinstance(PR.TooLarge(), OSError)


def test_a_folder_is_refused(tmp_path):
    with pytest.raises(OSError):
        PR.read_text(str(tmp_path))


@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_pipes_and_devices_are_refused_at_once(tmp_path, kind):
    path = tmp_path / "x"
    odd(path, kind)
    with pytest.raises(PR.NotRegularFile):
        PR.read_text(str(path))
    with pytest.raises(PR.NotRegularFile):
        PR.read_bytes(str(path), head=10)


# -- the commands and hooks -------------------------------------------------------
@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_data_md_that_is_no_file(tmp_path, kind):
    proj = tmp_path / "proj"
    proj.mkdir()
    odd(proj / "DATA.md", kind)
    (proj / "q.sql").write_text("DELETE FROM t;\n", encoding="utf-8")
    write = json.dumps({"session_id": "s", "hook_event_name": "PostToolUse",
                        "cwd": str(proj), "tool_name": "Write",
                        "tool_input": {"file_path": str(proj / "q.sql")}})
    done = truequery(proj, "hook", "--harness", "claude", stdin=write)
    assert "unguarded-update-delete" in done.stdout, (done.stdout, done.stderr)
    stop = json.dumps({"session_id": "s", "hook_event_name": "Stop",
                       "cwd": str(proj)})
    truequery(proj, "hook", "--harness", "claude", stdin=stop)
    done = truequery(proj, "review", ".")
    assert "unguarded-update-delete" in done.stdout, (done.stdout, done.stderr)
    truequery(proj, "context")


@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_sql_contract_and_metric_that_are_no_file(tmp_path, kind):
    proj = tmp_path / "proj"
    for folder in ("contracts", "metrics", "models"):
        (proj / folder).mkdir(parents=True)
    (proj / "DATA.md").write_text(DATA_MD, encoding="utf-8")
    (proj / "q.sql").write_text("DELETE FROM t;\n", encoding="utf-8")
    odd(proj / "x.sql", kind)
    odd(proj / "contracts" / "orders.yaml", kind)
    odd(proj / "metrics" / "revenue.yaml", kind)
    odd(proj / "models" / "schema.yml", kind)
    done = truequery(proj, "review", ".")
    assert "unguarded-update-delete" in done.stdout, (done.stdout, done.stderr)
    write = json.dumps({"session_id": "s", "hook_event_name": "PostToolUse",
                        "cwd": str(proj), "tool_name": "Write",
                        "tool_input": {"file_path": str(proj / "x.sql")}})
    truequery(proj, "hook", "--harness", "claude", stdin=write)
    stop = json.dumps({"session_id": "s", "hook_event_name": "Stop",
                       "cwd": str(proj)})
    truequery(proj, "hook", "--harness", "claude", stdin=stop)
    truequery(proj, "detect", "x.sql")
    truequery(proj, "context")


# -- `.truequery/` files, `ignore add` and `setup data` ----------------------------
def _lite_project(tmp_path: Path) -> Path:
    sys.path.insert(0, str(Path(__file__).parent))
    import answercheck_fixture as F
    return F.make(tmp_path / "proj", duck=False)


def _hook(proj: Path, payload: dict):
    return truequery(proj, "hook", "--harness", "claude", stdin=json.dumps(
        {"session_id": "s", "cwd": str(proj), **payload}))


@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_a_gitignore_in_truequery_that_is_no_file(tmp_path, kind):
    proj = _lite_project(tmp_path)
    (proj / ".truequery").mkdir()
    odd(proj / ".truequery" / ".gitignore", kind)
    (proj / "q.sql").write_text("SELECT COUNT(*) AS n FROM members\n",
                                encoding="utf-8")
    done = _hook(proj, {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                        "tool_input": {"command": "sqlite3 data/a.sqlite "
                                       "'SELECT COUNT(*) AS n FROM members'"}})
    assert done.returncode == 0, done.stderr
    _hook(proj, {"hook_event_name": "PostToolUse", "tool_name": "Write",
                 "tool_input": {"file_path": str(proj / "q.sql")}})
    assert _hook(proj, {"hook_event_name": "Stop"}).returncode == 0
    done = truequery(proj, "verify", "--query", "q.sql")
    assert done.returncode == 0, (done.stdout, done.stderr)
    # The evidence still goes in; the odd .gitignore is left as it was.
    assert (proj / ".truequery" / "evidence.jsonl").is_file()
    gitignore = proj / ".truequery" / ".gitignore"
    assert gitignore.is_symlink() if kind == "zero" else not gitignore.is_file()


@needs_posix
def test_a_gitignore_that_is_not_utf8_is_left_alone(tmp_path):
    proj = _lite_project(tmp_path)
    (proj / ".truequery").mkdir()
    gitignore = proj / ".truequery" / ".gitignore"
    gitignore.write_bytes(b"caf\xe9\n")
    (proj / "q.sql").write_text("SELECT COUNT(*) AS n FROM members\n",
                                encoding="utf-8")
    done = truequery(proj, "verify", "--query", "q.sql")
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert gitignore.read_bytes() == b"caf\xe9\n"


@needs_posix
def test_an_evidence_file_that_is_a_pipe_is_not_written(tmp_path):
    proj = _lite_project(tmp_path)
    (proj / ".truequery").mkdir()
    os.mkfifo(proj / ".truequery" / "evidence.jsonl")
    (proj / "q.sql").write_text("SELECT COUNT(*) AS n FROM members\n",
                                encoding="utf-8")
    done = truequery(proj, "verify", "--query", "q.sql")
    assert done.returncode in (0, 2, 3), (done.stdout, done.stderr)
    assert not (proj / ".truequery" / "evidence.jsonl").is_file()
    assert ("not written: `.truequery/evidence.jsonl` is not a regular file "
            "(a pipe or a device)") in done.stdout, done.stdout
    assert "Errno" not in done.stdout + done.stderr


@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_ignore_add_with_ignores_that_are_no_file(tmp_path, kind):
    proj = tmp_path / "proj"
    (proj / ".truequery").mkdir(parents=True)
    (proj / "DATA.md").write_text(DATA_MD, encoding="utf-8")
    (proj / "q.sql").write_text("DELETE FROM t;\n", encoding="utf-8")
    odd(proj / ".truequery" / "ignores.json", kind)
    done = truequery(proj, "ignore", "add", "sql/unguarded-update-delete",
                     "q.sql:1", "--reason", "a test table")
    assert done.returncode == 2, (done.stdout, done.stderr)
    assert "Traceback" not in done.stderr, done.stderr
    want = ("is not a regular file (a pipe or a device)" if kind == "fifo"
            else "is a symbolic link")
    assert ("truequery: ignore add: not written: `.truequery/ignores.json` "
            + want) in done.stderr, done.stderr


@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_setup_data_with_a_data_md_that_is_no_file(tmp_path, kind):
    proj = tmp_path / "proj"
    proj.mkdir()
    odd(proj / "DATA.md", kind)
    truequery(proj, "setup", "data", "--no")


def test_newline_empty_keeps_line_ends(tmp_path):
    path = tmp_path / "f.txt"
    path.write_bytes(b"a\r\nb\rc\n")
    assert PR.read_text(str(path), newline="") == "a\r\nb\rc\n"
    assert PR.read_text(str(path)) == "a\nb\nc\n"


@needs_posix
def test_open_stream_refuses_a_pipe_at_once(tmp_path):
    os.mkfifo(tmp_path / "p.csv")
    with pytest.raises(PR.NotRegularFile):
        PR.open_stream(str(tmp_path / "p.csv"))
    (tmp_path / "f.csv").write_text("a,b\n", encoding="utf-8")
    with PR.open_stream(str(tmp_path / "f.csv"), newline="") as handle:
        assert handle.read() == "a,b\n"


@needs_posix
def test_safewrite_never_writes_a_pipe(tmp_path):
    import signal
    from truequery import safewrite

    def waited(*_):
        raise TimeoutError("safewrite waited for a reader")
    os.mkfifo(tmp_path / "e.jsonl")
    old = signal.signal(signal.SIGALRM, waited)
    try:
        for mode in ("a", "w"):
            signal.alarm(5)
            with pytest.raises(OSError) as caught:
                safewrite.open_text(str(tmp_path), str(tmp_path / "e.jsonl"),
                                    mode)
            assert not isinstance(caught.value, TimeoutError)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


@needs_posix
def test_init_from_a_folder_with_a_pipe(tmp_path):
    proj = tmp_path / "proj"
    (proj / "data").mkdir(parents=True)
    (proj / "data" / "a.csv").write_text("id,n\n1,2\n", encoding="utf-8")
    os.mkfifo(proj / "data" / "b.csv")
    truequery(proj, "init", "--from", "data")


@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_review_names_a_sql_file_that_is_no_file(tmp_path, kind):
    proj = tmp_path / "proj"
    proj.mkdir()
    odd(proj / "x.sql", kind)
    done = truequery(proj, "review", ".")
    assert done.returncode == 3, (done.stdout, done.stderr)
    assert ("Not checked  1 file that is not a regular file (a pipe, a "
            "device or a folder): x.sql") in done.stdout, done.stdout
    assert "could not parse" not in done.stdout


# -- dbt's manifest ----------------------------------------------------------
LOAD = ("import sys; from truequery import dbtmanifest as DM\n"
        "try:\n    DM.load(sys.argv[1])\n"
        "except DM.ManifestError as exc:\n    print(exc)\n")


@needs_posix
@pytest.mark.parametrize("kind", ["fifo", "zero"])
def test_a_manifest_that_is_not_a_regular_file_is_refused(tmp_path, kind):
    target = tmp_path / "target"
    target.mkdir()
    odd(target / "manifest.json", kind)
    try:
        done = subprocess.run([sys.executable, "-c", LOAD,
                               str(target / "manifest.json")],
                              capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail("reading the manifest was still waiting after 20 s")
    assert done.returncode == 0, done.stderr
    assert "not a regular file" in done.stdout
