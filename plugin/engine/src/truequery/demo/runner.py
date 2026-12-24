"""Run `truequery demo`: offline SQLite shop, planted double count, fixed twin.

Runs `truequery verify --query` in-process inside an isolated temporary folder
(cleaning up automatically unless `--keep` is given) and formats the output for
an 80-column terminal and Windows' console (plain ASCII text).
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import tempfile
import textwrap
from pathlib import Path

from truequery.demo.shop import FIXED_NAME, PLANTED_NAME, make_shop, read_query

WIDTH = 80
FANOUT_RULE = "result/join-fanout"
RECEIPT_HEADING = "TrueQuery receipt"
CLEAN_FOUND = "no result findings by the checks that ran"

# Receipt lines start with a 13-character label column (e.g. "Checked      ").
_RECEIPT_LABEL = re.compile(
    r"^(Checked|Result|Found|Not checked|Evidence|Warning)( {2,})(.*)$"
)
_TABLE_ROW = re.compile(r"^[^|]*\|[^|]*")
_TABLE_SEP = re.compile(r"^-+\+-+")


def _wrap_verify_output(text: str, width: int = WIDTH) -> str:
    """Wrap long prose/receipt lines to `width` columns without breaking tables."""
    wrapped: list[str] = []
    for raw in text.splitlines():
        if not raw or len(raw) <= width:
            wrapped.append(raw)
            continue
        if _TABLE_ROW.match(raw) or _TABLE_SEP.match(raw):
            wrapped.append(raw)
            continue
        match = _RECEIPT_LABEL.match(raw)
        if match:
            prefix = match.group(1) + match.group(2)
            body = match.group(3)
            indent = " " * len(prefix)
            lines = textwrap.wrap(
                body,
                width=max(20, width - len(prefix)),
                break_long_words=False,
                break_on_hyphens=False,
            )
            if lines:
                wrapped.append(prefix + lines[0])
                for cont in lines[1:]:
                    wrapped.append(indent + cont)
                continue
        lines = textwrap.wrap(
            raw,
            width=width,
            subsequent_indent="  ",
            break_long_words=False,
            break_on_hyphens=False,
        )
        wrapped.extend(lines or [raw])
    return "\n".join(wrapped)


def _indent_sql(sql: str) -> str:
    return "\n".join(f"  {line}" if line else "" for line in sql.strip().splitlines())


@contextlib.contextmanager
def _isolated_env(xdg_root: Path):
    """Point XDG config/cache into a temp folder so the demo reads no user
    config and writes nothing outside its temporary directory."""
    keys = ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "MUSE_SESSION_ID")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ["XDG_CONFIG_HOME"] = str(xdg_root / "config")
    os.environ["XDG_CACHE_HOME"] = str(xdg_root / "cache")
    os.environ.pop("MUSE_SESSION_ID", None)
    try:
        yield
    finally:
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old


def _run_verify_query(project_root: Path, query_file: str) -> tuple[int, str, str]:
    """Run `truequery verify --query <query_file>` in-process inside project_root."""
    from truequery import cli

    prev_cwd = os.getcwd()
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    os.chdir(project_root)
    try:
        with (
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            code = cli.main(["verify", "--query", query_file])
    finally:
        os.chdir(prev_cwd)
    return code, stdout_buf.getvalue(), stderr_buf.getvalue()


def _resolve_keep_dir(keep: str) -> Path:
    """Create or validate the kept demo directory."""
    if keep == "":
        return Path(tempfile.mkdtemp(prefix="truequery-demo-")).resolve()
    target = Path(keep).resolve()
    if target.exists():
        if not target.is_dir() or any(target.iterdir()):
            raise ValueError(f"{target} is not an empty folder")
    else:
        target.mkdir(parents=True, exist_ok=True)
    return target


def run_demo(keep: str | None = None) -> int:
    """Build the shop, run verify --query on both queries, and print the demo.

    `keep`:
      - None: run in a temporary folder and delete it on exit.
      - "": run in a new temporary folder and keep it.
      - "<path>": run in <path> (new or empty) and keep it.
    """
    if keep is not None:
        try:
            project_root = _resolve_keep_dir(keep)
        except (OSError, ValueError) as exc:
            print(f"truequery demo: {exc}", file=sys.stderr)
            return 2
        return _execute_in_folder(project_root, kept=True)

    with tempfile.TemporaryDirectory(
        prefix="truequery-demo-", ignore_cleanup_errors=True
    ) as tmp:
        project_root = Path(tmp).resolve() / "shop"
        project_root.mkdir()
        return _execute_in_folder(project_root, kept=False)


def _execute_in_folder(project_root: Path, *, kept: bool) -> int:
    try:
        make_shop(project_root)
    except (OSError, FileExistsError) as exc:
        print(f"truequery demo: {exc}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(
        prefix="truequery-demo-env-", ignore_cleanup_errors=True
    ) as xdg_tmp:
        with _isolated_env(Path(xdg_tmp).resolve()):
            p_code, p_out, p_err = _run_verify_query(project_root, PLANTED_NAME)
            f_code, f_out, f_err = _run_verify_query(project_root, FIXED_NAME)

    planted_sql = read_query(PLANTED_NAME)
    fixed_sql = read_query(FIXED_NAME)

    sections = [
        "TrueQuery demo (offline, SQLite, no account)",
        "============================================",
        "A small shop in a temporary folder: 4 customers, 6 orders, 10 order_items.",
        "Three orders have multiple items, so joining orders to order_items repeats",
        "each order's amount once per item (true total revenue is 610, not 1120).",
        "",
        f"Step 1: Planted double count ({PLANTED_NAME})",
        "------------------------------------------",
        _indent_sql(planted_sql),
        "",
        f"$ truequery verify --query {PLANTED_NAME}   (exit {p_code})",
        "",
        _wrap_verify_output(p_out.rstrip()),
    ]
    if p_err.strip():
        sections.extend(["", _wrap_verify_output(p_err.rstrip())])

    sections.extend(
        [
            "",
            f"Step 2: Fixed query ({FIXED_NAME})",
            "-------------------------------",
            "Pre-aggregate order_items to one row per order in a CTE before joining.",
            "",
            _indent_sql(fixed_sql),
            "",
            f"$ truequery verify --query {FIXED_NAME}   (exit {f_code})",
            "",
            _wrap_verify_output(f_out.rstrip()),
        ]
    )
    if f_err.strip():
        sections.extend(["", _wrap_verify_output(f_err.rstrip())])

    summary_lines = [
        "",
        "Summary",
        "-------",
        "TrueQuery caught the join fan-out on planted.sql (revenue inflated from",
        "610 to 1120) and verified fixed.sql with a receipt.",
    ]
    if kept:
        summary_lines.append(f"Kept demo folder: {project_root}")
    else:
        summary_lines.append(
            "Temporary folder removed. Run `truequery demo --keep` to keep the files."
        )
    sections.extend(summary_lines)

    print("\n".join(sections))

    # Sanity-check the expected outcomes so regressions fail loudly.
    problems: list[str] = []
    if p_code != 1 or f"[{FANOUT_RULE}]" not in p_out:
        problems.append(
            f"expected {PLANTED_NAME} to exit 1 with [{FANOUT_RULE}] (got exit {p_code})"
        )
    if f_code != 0 or RECEIPT_HEADING not in f_out or CLEAN_FOUND not in f_out:
        problems.append(
            f"expected {FIXED_NAME} to exit 0 with a clean receipt (got exit {f_code})"
        )
    if problems:
        for msg in problems:
            print(f"truequery demo: {msg}", file=sys.stderr)
        return 1
    return 0


def cmd_demo(args) -> int:
    """CLI handler for `truequery demo`."""
    return run_demo(keep=getattr(args, "keep", None))
