"""Tests for .pre-commit-hooks.yaml, root pyproject.toml, and action.yml."""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import tomllib

import pytest
import yaml

from truequery import __version__

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ENGINE_SRC = os.path.join(ROOT, "plugin", "engine", "src")
ENV = {**os.environ, "PYTHONPATH": ENGINE_SRC}


def test_pre_commit_hooks_manifest_is_valid():
    path = os.path.join(ROOT, ".pre-commit-hooks.yaml")
    assert os.path.isfile(path)
    with open(path, encoding="utf-8") as handle:
        hooks = yaml.safe_load(handle)
    assert isinstance(hooks, list) and len(hooks) >= 1
    by_id = {h["id"]: h for h in hooks}
    assert "truequery" in by_id
    primary = by_id["truequery"]
    assert primary["entry"] == "truequery detect"
    assert primary["language"] == "python"
    assert primary["types"] == ["sql"]
    assert primary.get("require_serial") is True

    assert "truequery-python" in by_id
    both = by_id["truequery-python"]
    assert both["entry"] == "truequery detect"
    assert both["language"] == "python"
    assert both["types_or"] == ["sql", "python"]


def _allowed_pins():
    """`v` + __version__; for a pre-release (0.3.0b1), also the newest final
    release in the CHANGELOG, so CI snippets can stay on the stable release
    while a beta is out. Nothing older is allowed."""
    allowed = {f"v{__version__}"}
    if re.search(r"\d(a|b|rc)\d+$", __version__):
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as h:
            finals = re.findall(r"^## (\d+\.\d+\.\d+) \(", h.read(),
                                re.MULTILINE)
        assert finals, "CHANGELOG.md: no final release heading"
        allowed.add(f"v{finals[0]}")
    return allowed


def test_doc_snippets_match_current_version():
    """Every `rev:` and `@v...` in README.md and docs/ci-and-pre-commit.md
    is `v` + __version__ (or, during a pre-release, the newest final)."""
    allowed = _allowed_pins()
    expected = " or ".join(sorted(allowed))
    for rel in ("README.md", os.path.join("docs", "ci-and-pre-commit.md")):
        path = os.path.join(ROOT, rel)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        revs = re.findall(r"\brev:\s*(v[0-9A-Za-z._-]+)", text)
        action_refs = re.findall(r"Analytically-ai/truequery@(v[0-9A-Za-z._-]+)", text)
        assert revs, f"no rev: found in {rel}"
        assert action_refs, f"no Analytically-ai/truequery@v... found in {rel}"
        for rev in revs:
            assert rev in allowed, f"{rel} has rev: {rev}, want {expected}"
        for ref in action_refs:
            assert ref in allowed, f"{rel} has @{ref}, want {expected}"


# `rev: v1.2.3`, `rev: "1.2.3"`, and `@v1.2.3` with whatever comes before it.
PIN_REV = re.compile(r"""\brev:\s*["']?(v?\d[0-9A-Za-z._-]*)""")
PIN_AT = re.compile(r"([\w./-]*)@(v\d[0-9A-Za-z._-]*)")


def _version_pins(text):
    """(offset, pin) for each pin of ours. A pin on someone else's action
    (`actions/checkout@v4`) has its own version."""
    pins = [(m.start(1), m.group(1)) for m in PIN_REV.finditer(text)]
    for match in PIN_AT.finditer(text):
        owner = match.group(1)
        if not owner or owner.lower().split("/")[-1] == "truequery":
            pins.append((match.start(2), match.group(2)))
    return pins


def _newest_changelog_section():
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as handle:
        text = handle.read()
    # Keeps the newlines before it, so line numbers still hold.
    match = re.search(r"^## .*?(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    assert match, "CHANGELOG.md: no `## ` section found"
    return "\n" * text.count("\n", 0, match.start()) + match.group(0)


def test_version_pins_in_every_user_facing_doc_match_current_version():
    """Any `rev:` or `@v...` of ours, in the README, every doc and the
    newest CHANGELOG section, is `v` + __version__ (or, during a
    pre-release, the newest final release)."""
    allowed = _allowed_pins()
    expected = " or ".join(sorted(allowed))
    documents = {"CHANGELOG.md (newest section)": _newest_changelog_section()}
    paths = glob.glob(os.path.join(ROOT, "docs", "**", "*.md"), recursive=True)
    paths.append(os.path.join(ROOT, "README.md"))
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            documents[os.path.relpath(path, ROOT)] = handle.read()
    assert len(documents) > 2
    stale = [
        f"{rel}:{text.count(chr(10), 0, offset) + 1}: pins {pin}, "
        f"expected {expected}"
        for rel, text in documents.items()
        for offset, pin in _version_pins(text)
        if pin not in allowed
    ]
    assert not stale, "\n".join(stale)


def test_version_pin_guard_tells_ours_from_someone_elses():
    pins = [pin for _, pin in _version_pins(
        "rev: v0.0.1\nrev: \"0.0.2\"\n"
        "uses: Analytically-ai/truequery@v0.0.3\n"
        "the @v0.0.4 tag\n"
        "uses: actions/checkout@v4\n"
        "uses: someone/truequery-fork@v9\n"
        "claude plugin install truequery@analytically\n")]
    assert sorted(pins) == ["0.0.2", "v0.0.1", "v0.0.3", "v0.0.4"]


def test_root_pyproject_matches_engine_metadata():
    root_toml = os.path.join(ROOT, "pyproject.toml")
    engine_toml = os.path.join(ROOT, "plugin", "engine", "pyproject.toml")
    assert os.path.isfile(root_toml)
    with open(root_toml, "rb") as handle:
        root_cfg = tomllib.load(handle)
    with open(engine_toml, "rb") as handle:
        engine_cfg = tomllib.load(handle)

    assert root_cfg["project"]["name"] == engine_cfg["project"]["name"] == "truequery"
    assert root_cfg["project"]["description"] == engine_cfg["project"]["description"]
    assert root_cfg["project"]["dependencies"] == engine_cfg["project"]["dependencies"]
    assert root_cfg["project"]["scripts"] == engine_cfg["project"]["scripts"]
    assert root_cfg["project"]["requires-python"] == engine_cfg["project"]["requires-python"]
    assert "test" in root_cfg["project"]["optional-dependencies"]
    assert root_cfg["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "plugin/engine/src/truequery"
    ]


def test_pre_commit_entry_behaves_on_staged_filenames(tmp_path):
    """Simulate pre-commit passing staged filenames to `truequery detect`."""
    good = tmp_path / "good.sql"
    bad = tmp_path / "bad.sql"
    broken = tmp_path / "broken.sql"
    good.write_text("SELECT id, customer_id FROM orders WHERE id = 1;\n", encoding="utf-8")
    bad.write_text("DELETE FROM orders;\n", encoding="utf-8")
    broken.write_text("SELECT * FROM (((;\n", encoding="utf-8")

    proc_clean = subprocess.run(
        [sys.executable, "-m", "truequery.cli", "detect", str(good)],
        cwd=tmp_path,
        env=ENV,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc_clean.returncode == 0, proc_clean.stderr

    proc_bad = subprocess.run(
        [sys.executable, "-m", "truequery.cli", "detect", str(good), str(bad)],
        cwd=tmp_path,
        env=ENV,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc_bad.returncode == 1
    assert "sql/unguarded-update-delete" in proc_bad.stdout

    proc_unv = subprocess.run(
        [sys.executable, "-m", "truequery.cli", "detect", str(broken)],
        cwd=tmp_path,
        env=ENV,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc_unv.returncode == 3

    proc_allow = subprocess.run(
        [
            sys.executable,
            "-m",
            "truequery.cli",
            "detect",
            "--allow-unverified",
            str(broken),
        ],
        cwd=tmp_path,
        env=ENV,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc_allow.returncode == 0


def _extract_action_python() -> str:
    action_path = os.path.join(ROOT, "action.yml")
    with open(action_path, encoding="utf-8") as handle:
        action = yaml.safe_load(handle)
    run_step = [s for s in action["runs"]["steps"] if s.get("id") == "run"][0]
    script = run_step["run"]
    marker = '"${TQ_VENV_PYTHON}" -I - <<\'PY\'\n'
    py_start = script.index(marker) + len(marker)
    py_end = script.rindex("\nPY")
    return script[py_start:py_end]


def _make_fake_venv(tmp_path):
    """Create a fake venv layout with bin/truequery (POSIX) and Scripts/truequery.exe / .cmd."""
    venv_dir = tmp_path / "truequery-venv"
    bindir = venv_dir / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    tq_sh = bindir / "truequery"
    tq_sh.write_text(
        f'#!/bin/sh\nPYTHONPATH="{ENGINE_SRC}" exec "{sys.executable}" -m truequery.cli "$@"\n',
        encoding="utf-8",
    )
    tq_sh.chmod(0o755)

    scripts_dir = venv_dir / "Scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    tq_cmd = scripts_dir / "truequery.cmd"
    tq_cmd.write_text(
        f'@echo off\r\nset "PYTHONPATH={ENGINE_SRC}"\r\n"{sys.executable}" -m truequery.cli %*\r\n',
        encoding="utf-8",
    )
    return venv_dir


def test_action_setup_python_does_not_mutate_caller_environment():
    action_path = os.path.join(ROOT, "action.yml")
    with open(action_path, encoding="utf-8") as handle:
        action = yaml.safe_load(handle)
    setup_steps = [
        s for s in action["runs"]["steps"]
        if str(s.get("uses", "")).startswith("actions/setup-python@")
    ]
    assert setup_steps, "no actions/setup-python step found in action.yml"
    for step in setup_steps:
        assert step.get("id"), "setup-python step must have an id"
        with_cfg = step.get("with") or {}
        assert with_cfg.get("update-environment") is False, (
            "setup-python must set update-environment: false so caller Python is not mutated"
        )


def test_github_action_manifest_and_runner(tmp_path):
    action_path = os.path.join(ROOT, "action.yml")
    assert os.path.isfile(action_path)
    with open(action_path, encoding="utf-8") as handle:
        action = yaml.safe_load(handle)

    assert action["name"] == "TrueQuery"
    assert action["runs"]["using"] == "composite"
    inputs = action["inputs"]
    for key in (
        "path",
        "command",
        "fail-on",
        "dialect",
        "mode",
        "allow-unverified",
        "sarif-file",
        "summary",
    ):
        assert key in inputs, key

    py_code = _extract_action_python()
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "bad.sql").write_text("SELECT * FROM a WHERE x = NULL;\n", encoding="utf-8")
    summary_file = tmp_path / "summary.md"
    output_file = tmp_path / "output.txt"
    sarif_file = tmp_path / "out" / "report.sarif"
    venv_dir = _make_fake_venv(tmp_path)

    # On Windows, subprocess without shell looks for .exe unless PATHEXT / .cmd is resolved;
    # set TQ_VENV_DIR on POSIX to test full-path resolution without PATH, and put Scripts on PATH on Windows.
    env = {
        **os.environ,
        "TQ_VENV_DIR": "" if sys.platform == "win32" else str(venv_dir),
        "PATH": (
            f"{venv_dir / 'Scripts'}{os.pathsep}{os.environ.get('PATH', '')}"
            if sys.platform == "win32"
            else "/usr/bin:/bin"
        ),
        "TQ_PATH": str(proj),
        "TQ_COMMAND": "review",
        "TQ_FAIL_ON": "error",
        "TQ_DIALECT": "",
        "TQ_MODE": "",
        "TQ_ALLOW_UNVERIFIED": "false",
        "TQ_SARIF_FILE": str(sarif_file),
        "TQ_SUMMARY": "true",
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "GITHUB_OUTPUT": str(output_file),
    }
    proc = subprocess.run(
        [sys.executable, "-c", py_code],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1
    assert "sql/null-equality-comparison" in proc.stdout
    assert "TrueQuery receipt" in proc.stdout

    summary_text = summary_file.read_text(encoding="utf-8")
    assert "### TrueQuery" in summary_text
    assert "````text" in summary_text
    assert "TrueQuery receipt" in summary_text

    output_text = output_file.read_text(encoding="utf-8")
    assert "exit_code=1" in output_text
    assert f"sarif_file={sarif_file}" in output_text

    sarif_doc = json.loads(sarif_file.read_text(encoding="utf-8"))
    assert sarif_doc["version"] == "2.1.0"
    results = sarif_doc["runs"][0]["results"]
    assert any(r["ruleId"] == "sql/null-equality-comparison" for r in results)


# Stands in for subprocess.run on a Windows runner: the script's own stdout
# starts as cp1252, and text=True alone decodes a child's output as cp1252.
_WINDOWS_DRIVER = """
import json, subprocess, sys
sys.stdout.reconfigure(encoding="cp1252")
sys.stderr.reconfigure(encoding="cp1252")
RAW = sys.argv[1].encode("utf-8") + bytes([0x81]) + b"\\n"
calls = []
def fake_run(args, **kwargs):
    calls.append({"sarif": "--sarif" in args,
                  "env": (kwargs.get("env") or {}).get("PYTHONUTF8")})
    text = RAW.decode(kwargs.get("encoding") or "cp1252",
                      kwargs.get("errors") or "strict")
    with open(sys.argv[2], "w", encoding="utf-8") as handle:
        json.dump(calls, handle)
    return subprocess.CompletedProcess(args, 3, text, text)
subprocess.run = fake_run
exec(sys.argv[3])
"""


def test_action_logs_are_utf8_on_a_windows_runner(tmp_path):
    """We can't run a Windows runner here, so this drives the Action's real
    script with what differs there: cp1252 for its stdout and its pipes."""
    calls_file = tmp_path / "calls.json"
    sarif_file = tmp_path / "report.sarif"
    env = {**os.environ, "TQ_VENV_DIR": str(tmp_path), "TQ_PATH": ".",
           "TQ_SARIF_FILE": str(sarif_file), "TQ_SUMMARY": "false",
           "GITHUB_OUTPUT": str(tmp_path / "output.txt")}
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    # An arrow isn't in cp1252: writing it as cp1252 would crash the step.
    message = "rule \u2014 why \u00b7 more \u2192 end"
    proc = subprocess.run(
        [sys.executable, "-c", _WINDOWS_DRIVER, message, str(calls_file),
         _extract_action_python()],
        cwd=tmp_path, env=env, capture_output=True, timeout=60)
    assert proc.returncode == 3, proc.stderr.decode("utf-8", "replace")
    # Windows writes \r\n; what matters here is that the bytes are UTF-8.
    for stream in (proc.stdout, proc.stderr):
        assert stream.decode("utf-8").replace("\r\n", "\n") == message + "\ufffd\n"
    with open(calls_file, encoding="utf-8") as handle:
        calls = json.load(handle)
    assert [c["sarif"] for c in calls] == [False, True]  # both calls
    assert [c["env"] for c in calls] == ["1", "1"]
    assert sarif_file.read_text(encoding="utf-8") == message + "\ufffd\n"


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script")
def test_action_reads_a_real_child_process_as_utf8(tmp_path):
    """The same keywords on a real subprocess: the setting reaches the child
    and a stray byte doesn't crash the step."""
    bindir = tmp_path / "venv" / "bin"
    bindir.mkdir(parents=True)
    fake = bindir / "truequery"
    fake.write_text(
        "#!/bin/sh\n"
        "printf 'utf8=%s \\342\\200\\224 \\377\\n' \"$PYTHONUTF8\"\n"
        "exit 3\n", encoding="utf-8")
    fake.chmod(0o755)
    env = {**os.environ, "TQ_VENV_DIR": str(tmp_path / "venv"), "TQ_PATH": ".",
           "TQ_SUMMARY": "false",
           "GITHUB_OUTPUT": str(tmp_path / "output.txt")}
    env.pop("PYTHONUTF8", None)
    proc = subprocess.run(
        [sys.executable, "-c", _extract_action_python()],
        cwd=tmp_path, env=env, capture_output=True, timeout=60)
    assert proc.returncode == 3, proc.stderr.decode("utf-8", "replace")
    assert proc.stdout.decode("utf-8") == "utf8=1 \u2014 \ufffd\n"


def test_github_action_error_edges(tmp_path):
    """Invalid command or config error writes exit_code=2, warns on stderr, and leaves sarif_file empty."""
    py_code = _extract_action_python()
    proj = tmp_path / "proj"
    proj.mkdir()
    venv_dir = _make_fake_venv(tmp_path)
    base_env = {
        **os.environ,
        "TQ_VENV_DIR": "" if sys.platform == "win32" else str(venv_dir),
        "PATH": (
            f"{venv_dir / 'Scripts'}{os.pathsep}{os.environ.get('PATH', '')}"
            if sys.platform == "win32"
            else "/usr/bin:/bin"
        ),
    }

    # 1. Unsupported command
    out1 = tmp_path / "out1.txt"
    sarif1 = tmp_path / "sarif1.sarif"
    env1 = {
        **base_env,
        "TQ_PATH": str(proj),
        "TQ_COMMAND": "invalid-cmd",
        "TQ_SARIF_FILE": str(sarif1),
        "GITHUB_OUTPUT": str(out1),
    }
    proc1 = subprocess.run(
        [sys.executable, "-c", py_code],
        cwd=proj,
        env=env1,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc1.returncode == 2
    assert "exit_code=2" in out1.read_text(encoding="utf-8")
    assert not sarif1.exists()

    # 2. Invalid dialect (CLI exits 2 with empty stdout -> warns to stderr that SARIF was empty)
    out2 = tmp_path / "out2.txt"
    sarif2 = tmp_path / "sarif2.sarif"
    env2 = {
        **base_env,
        "TQ_PATH": str(proj),
        "TQ_COMMAND": "review",
        "TQ_DIALECT": "not-a-real-dialect",
        "TQ_SARIF_FILE": str(sarif2),
        "GITHUB_OUTPUT": str(out2),
    }
    proc2 = subprocess.run(
        [sys.executable, "-c", py_code],
        cwd=proj,
        env=env2,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc2.returncode == 2
    assert "exit_code=2" in out2.read_text(encoding="utf-8")
    assert "sarif_file=\n" in out2.read_text(encoding="utf-8")
    assert "SARIF output was empty" in proc2.stderr
    assert not sarif2.exists()


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt",
                    reason="needs POSIX symbolic links")
@pytest.mark.parametrize("sarif,link,shown", [
    ("truequery.sarif", "truequery.sarif", "truequery.sarif"),
    ("reports/truequery.sarif", "reports", "reports"),
])
def test_action_does_not_write_sarif_through_a_link(tmp_path, sarif, link,
                                                    shown):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "target.txt").write_text("the user's own file\n",
                                        encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "bad.sql").write_text("SELECT * FROM a WHERE x = NULL;\n",
                                  encoding="utf-8")
    os.symlink("../outside/target.txt" if link.endswith(".sarif")
               else "../outside", proj / link)
    venv_dir = _make_fake_venv(tmp_path)
    output_file = tmp_path / "output.txt"
    env = {**os.environ, "TQ_VENV_DIR": str(venv_dir), "PATH": "/usr/bin:/bin",
           "TQ_PATH": ".", "TQ_COMMAND": "review", "TQ_FAIL_ON": "error",
           "TQ_SARIF_FILE": sarif, "TQ_SUMMARY": "false",
           "GITHUB_WORKSPACE": str(proj), "GITHUB_OUTPUT": str(output_file)}
    proc = subprocess.run([sys.executable, "-c", _extract_action_python()],
                          cwd=proj, env=env, capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 1  # the finding decides, not the refusal
    assert (f"truequery action: did not write {sarif}: `{shown}` is a "
            "symbolic link") in proc.stderr
    assert sorted(os.listdir(outside)) == ["target.txt"]
    assert (outside / "target.txt").read_text(encoding="utf-8") == \
        "the user's own file\n"
    assert "sarif_file=\n" in output_file.read_text(encoding="utf-8")


# -- the Action's Python steps and the checked-out repository ----------------
# GitHub runs a composite step's `run:` in the checked-out repository, and
# `python -m x` or `python -` puts the current folder first on sys.path.
# A repository's own `venv/`, `pip/` or a module named like one the inline
# script imports must not run in the Action's steps.
PLANTED = ["venv/__main__.py", "pip/__main__.py", "ensurepip/__main__.py",
           "shlex.py", "subprocess.py"]


def _plant(repo):
    marker = repo / "RAN.txt"
    for rel in PLANTED:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"with open({str(marker)!r}, 'a') as f:\n"
            f"    f.write({rel!r} + '\\n')\n", encoding="utf-8")
    return marker


def _action_step(step_id: str) -> str:
    with open(os.path.join(ROOT, "action.yml"), encoding="utf-8") as handle:
        action = yaml.safe_load(handle)
    return [s for s in action["runs"]["steps"] if s.get("id") == step_id][0]["run"]


def _run_step(script: str, cwd, env, tmp_path):
    # As GitHub runs `shell: bash`.
    path = tmp_path / "step.sh"
    path.write_text(script, encoding="utf-8")
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail",
                           str(path)], cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=300)


# A Python started at a command's place in a shell line: a variable whose
# name holds PYTHON (quoted or not, `$X` or `${X}`), or python, python3,
# python3.12 (bare, by a path, or .exe). What follows it is its first
# argument, which must be -I.
_PY_CALL = re.compile(
    r"""(?:^|[;&|(]\s*|\b(?:then|do|else|exec|time|env)\s+)"""
    r"""("?\$\{?[A-Za-z_]*PYTHON[A-Za-z_]*\}?"?"""
    r"""|(?:[\w./${}"-]*/)?python(?:3(?:\.\d+)?)?(?:\.exe)?"?)(?=\s|$)(\s+\S+)?""")


def _python_calls_without_i(script: str) -> list[str]:
    """Each shell line in `script` (a step's `run:`) that starts a Python
    without -I. Heredoc bodies are the script's own Python, not shell. A
    Python held in a variable whose name lacks PYTHON isn't seen."""
    bad, heredoc = [], None
    for line in script.splitlines():
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            continue
        match = re.search(r"<<-?\s*'?\"?(\w+)", line)
        for call in _PY_CALL.finditer(line.strip()):
            if (call.group(2) or "").strip() != "-I":
                bad.append(line.strip())
        if match:
            heredoc = match.group(1)
    return bad


def test_the_python_call_check_sees_each_form():
    bad = [
        'python -m venv x', 'python3 - <<\'PY\'', 'python3.12 -c "x"',
        '/usr/bin/python3 -m pip install x', '"${TQ_SETUP_PYTHON}" -m venv v',
        '${VENV_PYTHON} -m pip install .', '$PYTHON -', 'cd x && python -m y',
        'if true; then python -m y; fi', '"${VENV_DIR}/bin/python" -m pip',
    ]
    for line in bad:
        assert _python_calls_without_i(line) == [line], line
    good = [
        'python -I -m venv x', '"${TQ_SETUP_PYTHON}" -I -m venv v',
        'VENV_PYTHON="${VENV_DIR}/bin/python"', 'if [ -x "${VENV_DIR}/bin/python" ]; then',
        'echo "venv_python=${VENV_PYTHON}" >> "$GITHUB_OUTPUT"',
        "python -I - <<'PY'\nimport subprocess\npython -m nothing\nPY",
    ]
    for line in good:
        assert _python_calls_without_i(line) == [], line


def test_every_python_call_in_the_action_is_isolated():
    with open(os.path.join(ROOT, "action.yml"), encoding="utf-8") as handle:
        action = yaml.safe_load(handle)
    scripts = [s["run"] for s in action["runs"]["steps"] if "run" in s]
    assert scripts
    calls = sum(len(_PY_CALL.findall(line.strip()))
                for script in scripts for line in script.splitlines())
    assert calls >= 3, "the Action's Python calls weren't found"
    for script in scripts:
        assert _python_calls_without_i(script) == []


@pytest.mark.skipif(os.name == "nt", reason="runs the step in bash with a POSIX venv")
def test_action_venv_step_runs_nothing_from_the_repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = _plant(repo)
    action = tmp_path / "action"
    (action / "plugin" / "engine").mkdir(parents=True)  # nothing to install
    runner_temp = tmp_path / "runner"
    runner_temp.mkdir()
    env = {**os.environ, "TQ_SETUP_PYTHON": sys.executable,
           "RUNNER_TEMP": str(runner_temp), "GITHUB_ACTION_PATH": str(action),
           "GITHUB_OUTPUT": str(tmp_path / "out.txt"),
           "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    proc = _run_step(_action_step("venv"), repo, env, tmp_path)
    assert not marker.exists(), marker.read_text(encoding="utf-8")
    # The real venv made the environment, and the real pip read the
    # (empty) engine folder and said it has nothing to install.
    assert (runner_temp / "truequery-venv" / "bin" / "python").exists()
    assert proc.returncode != 0
    assert "pyproject.toml" in proc.stderr + proc.stdout, (proc.stdout, proc.stderr)


@pytest.mark.skipif(os.name == "nt", reason="runs the step in bash with a POSIX venv")
def test_action_run_step_runs_nothing_from_the_repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = _plant(repo)
    (repo / "bad.sql").write_text("SELECT * FROM a WHERE x = NULL;\n",
                                  encoding="utf-8")
    # A stand-in for the venv's `truequery`, which (as a console script)
    # doesn't put the current folder on sys.path either: -P.
    venv_dir = tmp_path / "truequery-venv"
    (venv_dir / "bin").mkdir(parents=True)
    (venv_dir / "bin" / "truequery").write_text(
        f'#!/bin/sh\nPYTHONPATH="{ENGINE_SRC}" exec "{sys.executable}" -P '
        '-m truequery.cli "$@"\n', encoding="utf-8")
    (venv_dir / "bin" / "truequery").chmod(0o755)
    output_file = tmp_path / "output.txt"
    env = {**os.environ, "TQ_VENV_DIR": str(venv_dir),
           "TQ_VENV_PYTHON": sys.executable, "TQ_PATH": ".",
           "TQ_COMMAND": "detect", "TQ_FAIL_ON": "error", "TQ_SUMMARY": "false",
           "GITHUB_WORKSPACE": str(repo), "GITHUB_OUTPUT": str(output_file)}
    proc = _run_step(_action_step("run"), repo, env, tmp_path)
    assert not marker.exists(), marker.read_text(encoding="utf-8")
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "sql/null-equality-comparison" in proc.stdout
    assert "exit_code=1" in output_file.read_text(encoding="utf-8")
