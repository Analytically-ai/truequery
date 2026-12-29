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
import shutil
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


def _remove_temp_folder(tmp_root: Path) -> OSError | None:
    """Remove `tmp_root` and return any OSError instead of raising."""
    try:
        shutil.rmtree(tmp_root)
    except OSError as exc:
        return exc
    return None


def run_demo(keep: str | None = None) -> int:
    """Build the shop, run verify --query on both queries, and print the demo.

    `keep`:
      - None: run in a temporary folder and delete it on exit.
      - "": run in a new temporary folder and keep it.
      - "<path>": run in <path> (new or empty) and keep it.
    """
    try:
        os.getcwd()
    except OSError as exc:
        print(
            f"truequery demo: current working folder is gone or unreadable ({exc})",
            file=sys.stderr,
        )
        return 2

    if keep is not None:
        try:
            project_root = _resolve_keep_dir(keep)
            code = _execute_in_folder(project_root, kept=True)
        except (OSError, ValueError) as exc:
            print(f"truequery demo: {exc}", file=sys.stderr)
            return 2
        if code == 130:
            print(f"Kept demo folder: {project_root}", file=sys.stderr)
        return code

    tmp_root: Path | None = None
    try:
        tmp_root = Path(tempfile.mkdtemp(prefix="truequery-demo-")).resolve()
        project_root = tmp_root / "shop"
        project_root.mkdir()
        code = _execute_in_folder(project_root, kept=False)
    except OSError as exc:
        if tmp_root is not None:
            _remove_temp_folder(tmp_root)
        print(f"truequery demo: {exc}", file=sys.stderr)
        return 2
    except BaseException:
        if tmp_root is not None:
            _remove_temp_folder(tmp_root)
        raise

    rm_err = _remove_temp_folder(tmp_root)
    still_exists = tmp_root.exists()
    if code == 130:
        if rm_err is not None or still_exists:
            print(
                f"truequery demo: temporary folder left at {tmp_root}",
                file=sys.stderr,
            )
        return 130

    if rm_err is None and not still_exists:
        print(
            "\nTemporary folder removed. Run `uvx truequery demo --keep` to keep the files."
        )
    else:
        detail = f" ({rm_err})" if rm_err is not None else ""
        print(
            f"Could not remove temporary folder{detail}; left at: {tmp_root}",
            file=sys.stderr,
        )
    return code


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
            if p_code == 130:
                if p_err.strip():
                    print(p_err.rstrip(), file=sys.stderr)
                return 130
            f_code, f_out, f_err = _run_verify_query(project_root, FIXED_NAME)
            if f_code == 130:
                if f_err.strip():
                    print(f_err.rstrip(), file=sys.stderr)
                return 130

    # Sanity-check the expected outcomes before printing any summary claim.
    problems: list[str] = []
    if p_code != 1 or f"[{FANOUT_RULE}]" not in p_out:
        problems.append(
            f"expected {PLANTED_NAME} to exit 1 with [{FANOUT_RULE}] (got exit {p_code})"
        )
    if f_code != 0 or RECEIPT_HEADING not in f_out or CLEAN_FOUND not in f_out:
        problems.append(
            f"expected {FIXED_NAME} to exit 0 with a clean receipt (got exit {f_code})"
        )

    planted_sql = read_query(PLANTED_NAME)
    fixed_sql = read_query(FIXED_NAME)

    location_phrase = "a new folder" if kept else "a temporary folder"
    sections = [
        "TrueQuery demo (offline, SQLite, no account)",
        "============================================",
        f"A small shop in {location_phrase}: 4 customers, 6 orders, 10 order_items.",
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

    if not problems:
        summary_lines = [
            "",
            "Summary",
            "-------",
            "TrueQuery caught the join fan-out on planted.sql (revenue inflated from",
            "610 to 1120) and checked fixed.sql: no findings from the checks that ran.",
            "",
            "Next steps",
            "----------",
            "Try it on your own SQL:",
            "  uvx truequery detect <file.sql>",
            "  uvx truequery verify --query <file.sql>   (in a project with DATA.md)",
            "Install the plugin (Claude Code or Muse Code):",
            "  claude plugin marketplace add Analytically-ai/truequery",
            "  claude plugin install truequery@analytically",
            "  Muse Code: https://github.com/Analytically-ai/truequery#muse-code",
            "MCP for Cursor, VS Code (Copilot), Codex, Antigravity (early access):",
            "  uvx truequery mcp --print-config <client>",
            "  (client: cursor, vscode, codex or antigravity)",
        ]
    else:
        summary_lines = [
            "",
            "Summary",
            "-------",
            "Demo check did not match expected results:",
        ]
        for msg in problems:
            summary_lines.append(_wrap_verify_output(f"- {msg}"))

    if kept:
        summary_lines.extend(["", f"Kept demo folder: {project_root}"])
    sections.extend(summary_lines)

    print("\n".join(sections))

    if problems:
        for msg in problems:
            print(f"truequery demo: {msg}", file=sys.stderr)
        return 1
    return 0


def cmd_demo(args) -> int:
    """CLI handler for `truequery demo`."""
    return run_demo(keep=getattr(args, "keep", None))
