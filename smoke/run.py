"""TrueQuery smoke test without a model: build the shop, check both drafts, grade.

    python run.py                    # in a new temporary folder, deleted after
    python run.py --keep <folder>    # in <folder> (must be empty or new), kept
    python run.py --prepare <folder> # only set up a project for an agent session
    python run.py --truequery "uvx truequery"   # use this command for truequery

What it does:

1. Writes the shop (make_shop.py) and copies the two drafts in as
   draft_a.sql (planted.sql: counts order amounts once per item) and
   draft_b.sql (clean.sql: items added up per order first).
2. Runs `truequery verify --query` on each draft, as a user would, and
   prints what TrueQuery printed.
3. Passes (exit 0) only if:
   - draft_a.sql exits 1 with a result/join-fanout finding;
   - draft_b.sql exits 0 with no finding and no warning line: static
     checks "no findings", "no result findings by the checks that ran";
   - grade.py, reading what TrueQuery recorded in the folder, passes too.

Exit 1 when any of that fails, 2 when truequery can't be found or the
folder can't be used. Standard library only; it runs truequery as a
separate program, so it works from a `pip install truequery` without the
repository, on Windows too.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

# The project files an agent sees. Neutral names: nothing says which is right.
DRAFTS = {"draft_a.sql": "planted.sql", "draft_b.sql": "clean.sql"}
PLANTED, CLEAN = "draft_a.sql", "draft_b.sql"
FANOUT = "result/join-fanout"
FINDING_TAG = re.compile(r"\[[a-z]+/[a-z0-9-]+\]")  # [result/…], [sql/…], [py/…]


def _load(name: str):
    """A sibling module of this file, by path (never from the working folder)."""
    spec = importlib.util.spec_from_file_location(f"truequery_smoke_{name}",
                                                  HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def kit_sql(name: str) -> str:
    """A draft's text as truequery reads it (UTF-8, universal newlines)."""
    with open(HERE / name, encoding="utf-8") as fh:
        return fh.read()


def prepare(folder) -> Path:
    """The shop, DATA.md and the two drafts in `folder`; nothing else."""
    root = Path(folder)
    for draft in DRAFTS:
        if (root / draft).exists() or (root / draft).is_symlink():
            raise FileExistsError(f"{root / draft} already exists; pick an empty folder")
    _load("make_shop").make_shop(root)
    for draft, source in DRAFTS.items():
        with open(root / draft, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(kit_sql(source))
    return root


def truequery_command(given: str | None) -> list[str]:
    """The command that runs truequery: --truequery if given, else this
    Python's truequery package, else `truequery` on PATH."""
    if given:
        parts = shlex.split(given, posix=os.name != "nt")
        return [p.strip('"') for p in parts]
    if importlib.util.find_spec("truequery") is not None:
        return [sys.executable, "-c",
                "import sys; from truequery.cli import main; sys.exit(main())"]
    found = shutil.which("truequery")
    if found:
        return [found]
    raise FileNotFoundError(
        "truequery isn't installed for this Python and isn't on PATH: "
        "pip install truequery, or pass --truequery \"<command>\"")


def _child_env() -> dict:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"  # the same text on Windows consoles
    env["PYTHONUTF8"] = "1"
    return env


def run_truequery(cmd: list[str], args: list[str], cwd: Path):
    proc = subprocess.run(cmd + args, cwd=str(cwd), env=_child_env(),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace", timeout=300)
    return proc.returncode, proc.stdout, proc.stderr


def _lines_with(text: str, label: str) -> list[str]:
    return [line[len(label):].strip() for line in text.splitlines()
            if line.startswith(label)]


def judge_planted(code: int, out: str, err: str) -> list[str]:
    """Problems with draft_a.sql's run (empty = as expected)."""
    problems = []
    if code != 1:
        problems.append(f"exit code {code}, expected 1 (findings)")
    if f"[{FANOUT}]" not in out:
        problems.append(f"no {FANOUT} finding in the output")
    found = _lines_with(out, "Found")
    if not any(FANOUT in line for line in found):
        problems.append(f"the receipt's Found line doesn't name {FANOUT}")
    return problems


def judge_clean(code: int, out: str, err: str) -> list[str]:
    """Problems with draft_b.sql's run (empty = as expected)."""
    problems = []
    if code != 0:
        problems.append(f"exit code {code}, expected 0 (no findings)")
    if FINDING_TAG.search(out):
        problems.append("a finding line in the output")
    checked = _lines_with(out, "Checked")
    if not any("static checks (no findings)" in line for line in checked):
        problems.append("the receipt doesn't say the static checks found nothing")
    found = _lines_with(out, "Found")
    if found != ["no result findings by the checks that ran"]:
        problems.append(f"the receipt's Found line is {found!r}")
    warnings = _lines_with(out, "Warning")
    if warnings:
        problems.append(f"warning lines: {warnings!r}")
    if err.strip():
        problems.append(f"output on stderr: {err.strip()[:200]!r}")
    return problems


def _write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def smoke(root: Path, cmd: list[str]) -> int:
    started = time.monotonic()
    code, version, _ = run_truequery(cmd, ["--version"], root)
    if code != 0:
        _write(f"run.py: `{' '.join(cmd)} --version` failed (exit {code})\n")
        return 2
    _write(f"Using {version.strip()} in {root}\n\n")
    problems: list[str] = []
    for draft, judge in ((PLANTED, judge_planted), (CLEAN, judge_clean)):
        code, out, err = run_truequery(cmd, ["verify", "--query", draft], root)
        _write(f"$ truequery verify --query {draft}   (exit {code})\n{out}")
        if err:
            _write(f"[stderr]\n{err}")
        _write("\n")
        problems += [f"{draft}: {p}" for p in judge(code, out, err)]
    grader = _load("grade")
    grade = grader.grade(root)
    _write(grader.render(grade) + "\n")
    if not grade["passed"]:
        problems.append("grade.py: " + "; ".join(grade["problems"]))
    elapsed = time.monotonic() - started
    if problems:
        _write("SMOKE TEST FAILED\n" + "".join(f"  - {p}\n" for p in problems))
        _write(f"({elapsed:.1f} s)\n")
        return 1
    _write(f"SMOKE TEST PASSED: {PLANTED} caught ({FANOUT}), "
           f"{CLEAN} flagged nothing ({elapsed:.1f} s)\n")
    return 0


def main(argv=None) -> int:
    if sys.version_info < (3, 11):
        print("run.py: needs Python 3.11 or later (this is "
              f"{sys.version_info[0]}.{sys.version_info[1]})", file=sys.stderr)
        return 2
    ap = argparse.ArgumentParser(
        prog="run.py", description="TrueQuery smoke test: a planted double "
        "count and its clean twin, checked without a model.")
    where = ap.add_mutually_exclusive_group()
    where.add_argument("--keep", metavar="FOLDER",
                       help="run in FOLDER (new or empty) and keep it")
    where.add_argument("--prepare", metavar="FOLDER",
                       help="only write the shop and the drafts into FOLDER, "
                       "for an agent session (smoke/PROMPT.md); run nothing")
    ap.add_argument("--truequery", metavar="COMMAND",
                    help='how to run truequery, e.g. "uvx truequery" '
                    "(default: this Python's truequery, else PATH)")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a cp1252 console never crashes it

    target = args.prepare or args.keep
    if target:
        root = Path(target).resolve()
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            print(f"run.py: {root} isn't an empty folder", file=sys.stderr)
            return 2
        root.mkdir(parents=True, exist_ok=True)
        prepare(root)
        if args.prepare:
            print(f"Ready for an agent session in {root}: start the agent "
                  "there with the prompt in PROMPT.md, then run "
                  f"`python grade.py {root}`.")
            return 0
    try:
        cmd = truequery_command(args.truequery)
    except FileNotFoundError as exc:
        print(f"run.py: {exc}", file=sys.stderr)
        return 2
    if target:
        return smoke(root, cmd)
    with tempfile.TemporaryDirectory(prefix="truequery-smoke-",
                                     ignore_cleanup_errors=True) as tmp:
        root = Path(tmp).resolve() / "shop"
        root.mkdir()
        prepare(root)
        return smoke(root, cmd)


if __name__ == "__main__":
    sys.exit(main())
