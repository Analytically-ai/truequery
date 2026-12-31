"""Build every agent's TrueQuery package from the one source.

    python tools/build_packages.py                 # build all, then validate
    python tools/build_packages.py --target codex  # only these targets
    python tools/build_packages.py --check         # compare, write nothing

Sources: packaging/source/ (manifest, MCP server, hooks) and the skill in
plugin/skills/truequery/ (written by tools/generate_skill.py). Targets:
packaging/targets/<name>/target.py (interface in
packaging/targets/README.md). Claude Code and Muse Code build into
plugin/; the others into packages/<name>/.

A build runs each agent's own validator when it is on PATH and says
"skipped: <validator> not installed" when it isn't (never a pass).
Exit 0 when every target built (and every validator that ran passed);
1 when a target is missing or failed, or a validator failed. `--check`
builds into a temporary folder and exits 1, listing the files, when a
committed package differs from a fresh build or a target is missing.
Exit 2 when the source itself can't be read.
"""

from __future__ import annotations

import argparse
import os
import importlib.util
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_packaging(root: Path):
    """packaging/build.py as `truequery_packaging` (the folder's own name
    would shadow the PyPI library `packaging`)."""
    name = "truequery_packaging"
    path = root / "packaging" / "build.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _size(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n >= 1024 else f"{n} B"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="build_packages.py",
        description="Build TrueQuery's agent packages from one source.")
    parser.add_argument("--check", action="store_true",
                        help="compare a fresh build with the committed "
                             "packages; write nothing")
    parser.add_argument("--target", action="append", metavar="NAME",
                        help="build only this target (repeatable)")
    parser.add_argument("--no-validate", action="store_true",
                        help="don't run the agents' validators")
    parser.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    pk = load_packaging(root)
    started = time.monotonic()
    try:
        source = pk.load_source(root)
        names = args.target or pk.target_names(root)
        if args.check:
            outcomes, problems = pk.check(source, names)
        else:
            outcomes = pk.build_into(source, root, names)
            problems = [f"{o.name}: {o.error}" for o in outcomes if o.error]
    except pk.BuildError as exc:
        print(f"build_packages: {exc}", file=sys.stderr)
        return 2
    elapsed = time.monotonic() - started

    for o in outcomes:
        if o.error:
            print(f"{o.name:12} {o.error}")
        else:
            print(f"{o.name:12} {o.output}/: {len(o.files)} files, "
                  f"{_size(o.bytes)}")
    print(f"version {source.version}; {elapsed:.2f} s")

    if args.check:
        if problems:
            print("\nCommitted packages differ from a fresh build:")
            for line in problems:
                print(f"  {line}")
            if any(o.error.startswith("target missing") for o in outcomes):
                print("A missing target needs its "
                      "packaging/targets/<name>/target.py.")
            if any(not line.split(": ", 1)[1].startswith("target missing")
                   for line in problems):
                print("Run `python tools/build_packages.py` and commit the "
                      "result.")
            return 1
        print("Committed packages match a fresh build.")
        return 0

    failed = bool(problems)
    if not args.no_validate:
        pk.validate_all(source, outcomes)
        print()
        for o in outcomes:
            if o.result is not None:
                detail = o.result.detail.replace(f"{root}{os.sep}", "")
                print(f"{o.name:12} {detail}")
                if o.result.status == "failed":
                    failed = True
                    print(o.result.output.rstrip())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
