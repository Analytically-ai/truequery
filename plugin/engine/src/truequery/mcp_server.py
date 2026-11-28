"""Stdio Model Context Protocol (MCP) server for TrueQuery (stdlib only).

Exposes five read-only TrueQuery engine tools over newline-delimited
JSON-RPC 2.0 on stdin/stdout (UTF-8, LF-only):

- ``truequery_context``  -> ``truequery context``
- ``truequery_detect``   -> ``truequery detect``
- ``truequery_review``   -> ``truequery review``
- ``truequery_rules``    -> ``truequery rules``
- ``truequery_verify``   -> ``truequery verify``

Protocol versions supported:
- Stateless (no ``initialize`` handshake required): ``2026-07-28`` via
  ``server/discover`` and ``params._meta["io.modelcontextprotocol/protocolVersion"]``
- Handshake (``initialize`` + ``notifications/initialized``):
  ``2025-11-25``, ``2025-06-18``, ``2025-03-26``, ``2024-11-05``

Stdout isolation:
- At server startup, a private handle to the real binary stdout is kept
  exclusively for JSON-RPC frames, and ``sys.stdout`` is redirected to
  ``sys.stderr``. No stray ``print`` can ever corrupt the protocol stream.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import traceback
from typing import Any, BinaryIO, TextIO

from truequery import __version__

SERVER_NAME = "truequery"

# Ordered newest-first.
STATELESS_VERSIONS: tuple[str, ...] = ("2026-07-28",)
HANDSHAKE_VERSIONS: tuple[str, ...] = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
SUPPORTED_VERSIONS: tuple[str, ...] = STATELESS_VERSIONS + HANDSHAKE_VERSIONS
ANNOTATIONS_VERSIONS: frozenset[str] = frozenset({
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
})

META_PROTOCOL_KEY = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"

# JSON-RPC 2.0 / MCP error codes.
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_NOT_INITIALIZED = -32002
ERR_UNSUPPORTED_VERSION = -32022

MAX_LINE_BYTES = 2 * 1024 * 1024  # 2 MB cap per JSON-RPC request frame
MAX_OUTPUT_CHARS = 50_000         # cap tool result text

_SLUG_RE = re.compile(r"^[a-z]+/[a-z0-9-]+$")
_DATASET_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PROJECT_SCAN_SKIP = frozenset({
    "target", "dbt_packages", "node_modules", ".venv", "venv",
    ".git", ".truequery", "__pycache__",
})
_PROJECT_CODE_SUFFIXES = (".sql", ".dbt", ".jinja", ".py")

CLIENTS: tuple[str, ...] = (
    "claude",
    "cursor",
    "vscode",
    "codex",
    "antigravity",
    "windsurf",
)

CLIENT_ALIASES: dict[str, str] = {
    "gemini": "antigravity",
}

CLIENT_DOCS: dict[str, dict[str, str]] = {
    "claude": {
        "label": "Claude Code",
        "url": "https://code.claude.com/docs/en/mcp",
    },
    "cursor": {
        "label": "Cursor",
        "url": "https://cursor.com/docs/mcp",
    },
    "vscode": {
        "label": "VS Code (GitHub Copilot)",
        "url": "https://code.visualstudio.com/docs/agent-customization/mcp-servers",
    },
    "codex": {
        "label": "Codex",
        "url": "https://developers.openai.com/codex/mcp",
    },
    "antigravity": {
        "label": "Antigravity (IDE and CLI)",
        "url": "https://antigravity.google/docs/mcp",
    },
    "windsurf": {
        "label": "Windsurf",
        "url": "https://docs.windsurf.com/windsurf/cascade/mcp",
    },
}

_READONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "openWorldHint": False,
    "idempotentHint": True,
}

# Tool metadata: descriptions are kept concise (< 400 chars) for LLM selection.
TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "truequery_context",
        "description": (
            "Read this project's DATA.md, stack, dialect, and contracts before "
            "writing or changing SQL or pandas code. Pass target for one file "
            "or folder. Offline and read-only: never executes SQL, never "
            "connects to any database, and never modifies project files."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "target": {
                    "type": "string",
                    "description": (
                        "Optional relative path to a SQL file or folder "
                        "inside the project root."
                    ),
                },
            },
        },
    },
    {
        "name": "truequery_detect",
        "description": (
            "Run TrueQuery's offline static checker on one or more SQL or "
            "Python files or folders after you write or change code. Catches "
            "SQL and pandas patterns that silently return wrong answers. Never "
            "executes SQL, never connects to any database, and never edits files."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["paths"],
            "properties": {
                "paths": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string"},
                    "description": (
                        "One or more file or folder paths inside the project root."
                    ),
                },
            },
        },
    },
    {
        "name": "truequery_review",
        "description": (
            "Run a full TrueQuery review and print the TrueQuery receipt (what "
            "was checked, what was found, and what was not checked) after "
            "changing SQL or pandas code and before saying the task is done. "
            "Never executes your SQL or connects to remote databases; set "
            "data=true to also verify local data files read-only against contracts."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional file or folder paths inside the project root "
                        "(defaults to the whole project)."
                    ),
                },
                "data": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "When true, also verify local CSV, JSONL, JSON, Parquet, "
                        "SQLite, or DuckDB data read-only against contracts."
                    ),
                },
            },
        },
    },
    {
        "name": "truequery_rules",
        "description": (
            "List TrueQuery's checker rules and effective settings, or inspect "
            "one practice record (statement, rationale, fix, and executable "
            "proof) by slug. Set all=true to include unimplemented practices. "
            "Offline and read-only; never changes rule settings."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "slug": {
                    "type": "string",
                    "description": (
                        "Optional practice slug (for example "
                        "'sql/not-in-nullable-subquery')."
                    ),
                },
                "all": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include unimplemented standard practices.",
                },
            },
        },
    },
    {
        "name": "truequery_verify",
        "description": (
            "Verify local data files (CSV, JSONL, JSON, Parquet) and local "
            "SQLite or DuckDB databases read-only against contracts/*.yaml. "
            "Checks keys, nullability, statuses, time zones, paths, sizes, and "
            "freshness. Never modifies your data or connects to remote databases."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "datasets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional dataset names from contracts/ to verify "
                        "(defaults to every local dataset contract)."
                    ),
                },
            },
        },
    },
)

TOOL_NAMES: frozenset[str] = frozenset(spec["name"] for spec in TOOL_SPECS)


class ToolInputError(ValueError):
    """Raised when a tool receives invalid, unknown, or out-of-root arguments."""


def validate_root(root: str | None) -> str:
    """Validate and resolve the server root directory.

    Follows symlinks via ``os.path.realpath``. Raises ``ValueError`` if the
    root does not exist or is not a directory (for example, a regular file).
    """
    raw = os.getcwd() if root is None else root
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ValueError(f"invalid --root path: {raw!r}")
    if not os.path.exists(raw):
        raise ValueError(f"--root does not exist: {raw}")
    real = os.path.realpath(raw)
    if not os.path.isdir(real):
        raise ValueError(f"--root must be a directory, not a file: {raw}")
    return real


def resolve_in_root(raw_path: Any, real_root: str) -> str:
    """Resolve a user-supplied path and verify it stays inside ``real_root``.

    Returns a relative path under ``real_root`` (``"."`` when equal to root).
    Rejects paths starting with ``"-"``, null bytes, ``..`` escapes, and
    symlinks pointing outside ``real_root``.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ToolInputError("path must be a non-empty string")
    if "\x00" in raw_path:
        raise ToolInputError("path must not contain null bytes")
    if raw_path.startswith("-"):
        raise ToolInputError(
            f"path {raw_path!r} must not start with '-' "
            "(prefix relative paths with './')"
        )
    candidate = (
        raw_path if os.path.isabs(raw_path)
        else os.path.join(real_root, raw_path)
    )
    real_target = os.path.realpath(candidate)
    try:
        common = os.path.commonpath([real_root, real_target])
    except ValueError:
        common = ""
    if common != real_root:
        raise ToolInputError(
            f"path {raw_path!r} resolves outside the server root ({real_root}). "
            "Pass a path inside the project root, or restart the server with --root <dir>."
        )
    rel = os.path.relpath(real_target, real_root)
    if rel.startswith("-"):
        rel = os.path.join(".", rel)
    return rel


def _is_in_root(path: str, real_root: str) -> bool:
    """True when ``path`` resolves (following symlinks) inside ``real_root``."""
    try:
        real_target = os.path.realpath(path)
        return os.path.commonpath([real_root, real_target]) == real_root
    except ValueError:
        return False


def _root_rel_link(path: str, real_root: str) -> str:
    """Display path of a symlinked file relative to ``real_root`` without
    following the final symlink itself."""
    abs_p = os.path.abspath(path)
    parent_real = os.path.realpath(os.path.dirname(abs_p))
    try:
        if os.path.commonpath([real_root, parent_real]) == real_root:
            rel_parent = os.path.relpath(parent_real, real_root)
            joined = (
                os.path.basename(abs_p) if rel_parent == "."
                else os.path.join(rel_parent, os.path.basename(abs_p))
            )
            return joined.replace(os.sep, "/")
    except ValueError:
        pass
    return os.path.relpath(abs_p, real_root).replace(os.sep, "/")


def has_project_files(real_root: str) -> bool:
    """True when ``real_root`` looks like a project TrueQuery can inspect:
    has ``DATA.md``, ``contracts/``, ``dbt_project.yml``, or any SQL/Python
    file inside ``real_root`` (matching how ``truequery context`` judges a
    project, while ignoring symlinks pointing outside ``real_root``)."""
    for marker in ("DATA.md", "dbt_project.yml"):
        cand = os.path.join(real_root, marker)
        if os.path.isfile(cand) and _is_in_root(cand, real_root):
            return True
    contracts_dir = os.path.join(real_root, "contracts")
    if os.path.isdir(contracts_dir) and _is_in_root(contracts_dir, real_root):
        return True
    checked_dirs = 0
    for dirpath, dirnames, filenames in os.walk(real_root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _PROJECT_SCAN_SKIP and not d.startswith(".")
        )
        for name in filenames:
            if name.lower().endswith(_PROJECT_CODE_SUFFIXES):
                if _is_in_root(os.path.join(dirpath, name), real_root):
                    return True
        checked_dirs += 1
        if checked_dirs >= 500:
            break
    return False


def _validate_args_dict(arguments: Any, allowed_keys: frozenset[str],
                        required_keys: frozenset[str] = frozenset()) -> dict[str, Any]:
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ToolInputError("arguments must be a JSON object")
    unknown = sorted(set(arguments) - allowed_keys)
    if unknown:
        raise ToolInputError(
            f"unknown argument(s): {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(allowed_keys)) or 'none'})"
        )
    missing = sorted(required_keys - set(arguments))
    if missing:
        raise ToolInputError(
            f"missing required argument(s): {', '.join(missing)}"
        )
    return arguments


def _validate_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ToolInputError(f"argument {name!r} must be a boolean")
    return value


def _validate_path_list(value: Any, name: str, real_root: str,
                        allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list):
        raise ToolInputError(f"argument {name!r} must be a list of path strings")
    if not allow_empty and not value:
        raise ToolInputError(f"argument {name!r} must contain at least one path")
    return [resolve_in_root(item, real_root) for item in value]


def _validate_slug(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError("argument 'slug' must be a non-empty string")
    if value.strip().lower() == "set":
        raise ToolInputError(
            "rule settings are human-only and cannot be changed through MCP"
        )
    if value.startswith("-") or not _SLUG_RE.match(value):
        raise ToolInputError(
            f"invalid rule slug {value!r} (expected '<domain>/<name>', "
            "for example 'sql/not-in-nullable-subquery')"
        )
    return value


def _validate_datasets(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise ToolInputError("argument 'datasets' must be a list of dataset names")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ToolInputError("each dataset name must be a non-empty string")
        if item.startswith("-") or not _DATASET_RE.match(item):
            raise ToolInputError(
                f"invalid dataset name {item!r} "
                "(must not start with '-' or contain path separators)"
            )
        out.append(item)
    return out


def _count_verify_verified(out: str) -> int:
    """Count datasets that actually had passing checks in ``truequery verify``."""
    return sum(1 for ln in out.splitlines() if ln.startswith("Verified     "))


def _count_receipt_verified(out: str) -> int:
    """Count datasets verified against data in a ``TrueQuery receipt``."""
    lines = out.splitlines()
    count = 0
    in_verified = False
    for ln in lines:
        if ln.startswith("Verified     against the data:"):
            count = 1
            in_verified = True
        elif in_verified:
            if ln.startswith(" " * 13) and ln.strip():
                count += 1
            else:
                break
    return count


def _verify_zero_status(out: str) -> str:
    """Honest status phrase for data verification when exit code is 0."""
    n = _count_verify_verified(out)
    if n == 0:
        if "the data reader isn't installed" in out or "the data reader is too old" in out:
            return "nothing verified: the data reader isn't available (see Not checked below)"
        if (
            "no contract points at local data" in out
            or "skipped (no location)" in out
        ):
            return "nothing verified: no contract points at local data"
        return "nothing verified: no local data was read"
    ds = "1 dataset matches its contract" if n == 1 else f"{n} datasets match their contracts"
    has_unchecked = any(
        ln.startswith(("Not checked  ", "Not verified "))
        for ln in out.splitlines()
    )
    if has_unchecked:
        return f"verified: {ds}; other data was not checked"
    return f"verified: {ds}"


def _review_data_zero_suffix(out: str) -> str:
    """Honest data-verification phrase appended to ``truequery_review`` (data=true)."""
    n = _count_receipt_verified(out)
    if n == 0:
        if "the data reader isn't installed" in out or "the data reader is too old" in out:
            return "nothing verified: the data reader isn't available"
        if (
            "no contract points at a local data file" in out
            or "no contract points at local data" in out
            or "the contract doesn't say where the data is" in out
        ):
            return "nothing verified: no contract points at local data"
        return "nothing verified: no local data was read"
    ds = "1 dataset matches its contract" if n == 1 else f"{n} datasets match their contracts"
    has_unchecked_data = any(
        ln.startswith(("Not verified ", "Not checked  data files:"))
        for ln in out.splitlines()
    )
    if has_unchecked_data:
        return f"verified: {ds} (other data was not checked)"
    return f"verified: {ds}"


def _status_line(
    tool_name: str,
    exit_code: int,
    real_root: str,
    out: str = "",
    *,
    data_requested: bool = False,
) -> tuple[str, bool]:
    """Translate a CLI exit code and actual output into a plain-English
    header line and ``isError``. Never claims data was verified unless at
    least one dataset was actually checked against its contract."""
    if exit_code == 2:
        return "tool could not run: invalid input or configuration error", True
    if tool_name == "truequery_context":
        return f"project context loaded (root: {real_root})", False
    if tool_name == "truequery_rules":
        return "rules loaded", False
    if tool_name == "truequery_verify":
        if exit_code == 0:
            return _verify_zero_status(out), False
        if exit_code == 1:
            return "data failures found: data breaks one or more contracts", False
        if exit_code == 3:
            return "not everything could be verified: see Not checked below", False
        return "verification finished with an unexpected status", True
    # truequery_detect / truequery_review
    skipped_outside = "outside the project root:" in out
    if exit_code == 0:
        base = (
            "not everything could be checked: see Not checked below"
            if skipped_outside
            else "no findings by the checks that ran"
        )
        if tool_name == "truequery_review" and data_requested:
            return f"{base}; {_review_data_zero_suffix(out)}", False
        return base, False
    if exit_code == 1:
        return "findings reported: review the details below", False
    if exit_code == 3:
        return "not everything could be checked: see Not checked below", False
    return "check finished with an unexpected status", True


def _adapt_mcp_output(
    tool_name: str, out: str, argv: list[str], real_root: str
) -> str:
    """Rewrite CLI-only flags/hints in tool output to MCP arguments and add
    context that an MCP agent needs (rules legend, missing DATA.md/contracts)."""
    if not out:
        return out

    if tool_name == "truequery_rules":
        out = out.replace("; use --all)", "; pass all: true)")
        # Listing rules (no specific slug passed): prepend a one-line legend.
        has_slug = any(not a.startswith("-") for a in argv[1:])
        if not has_slug and out.strip():
            legend = (
                "Legend: [on/off] = whether the rule runs; "
                "immediate = runs after each edit, stop = runs at the end of the turn."
            )
            out = f"{legend}\n{out}"
        return out

    if tool_name == "truequery_context":
        from truequery import project as P

        out = re.sub(
            r"check it before writing code: truequery verify ([^)]+)\)",
            lambda m: (
                "check it before writing code with truequery_verify "
                f"(datasets: {json.dumps(m.group(1).split())}))"
            ),
            out,
        )
        out = out.replace(
            "run truequery verify before writing code",
            "call truequery_verify before writing code",
        )
        out = out.replace(
            "(truequery verify checks them all)",
            "(truequery_verify checks them all)",
        )
        has_target = "--target" in argv
        lines = out.splitlines()
        new_lines: list[str] = []
        had_stale = False
        outside_lines: list[str] = []
        for ln in lines:
            if ln == "CONTEXT_STALE":
                had_stale = True
                continue
            if not has_target and ln == "(target references no tables)":
                new_lines.append(
                    "(no target passed; pass target to inspect contracts "
                    "and tables for a specific file or folder)"
                )
                continue
            if ln.startswith("Not checked  ") and "outside the project root:" in ln:
                outside_lines.append(ln)
                continue
            new_lines.append(ln)

        data_md = os.path.join(real_root, "DATA.md")
        has_data_md = os.path.isfile(data_md) and _is_in_root(data_md, real_root)
        try:
            contracts = P.load_contracts(real_root)
        except Exception:
            contracts = {}

        if not has_data_md and not contracts:
            new_lines.append(
                "No DATA.md and no contracts found: run `truequery init` "
                "on the CLI to create them."
            )
        elif not has_data_md and contracts:
            n = len(contracts)
            word = "1 contract" if n == 1 else f"{n} contracts"
            new_lines.append(
                f"No DATA.md found (using defaults; {word} loaded): "
                "run `truequery init` on the CLI to create DATA.md."
            )
        elif has_data_md and not contracts:
            if had_stale:
                new_lines.append(
                    "DATA.md has no tq-config block and no contracts were found: "
                    "run `truequery init` on the CLI."
                )
            else:
                new_lines.append(
                    "No contracts found in contracts/: add contracts/*.yaml "
                    "(or run `truequery init --from <data>` on the CLI)."
                )
        elif had_stale:
            new_lines.append(
                "DATA.md has no tq-config block (using defaults): "
                "run `truequery init` on the CLI to configure stack and dialect."
            )

        new_lines.extend(outside_lines)
        return "\n".join(new_lines) + ("\n" if out.endswith("\n") else "")

    # truequery_review / truequery_detect / truequery_verify
    out = out.replace(
        "Run `truequery review --data` to check",
        "Call `truequery_review` with `data: true` (or `truequery_verify`) to check",
    )
    out = out.replace("(--json lists all)", "(pass narrower paths to see the rest)")
    out = out.replace("`truequery verify`", "`truequery_verify`")
    return out


def _cap_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    total = len(text)
    notice = (
        f"\n\n[Output truncated at {limit:,} characters "
        f"(total {total:,} characters). Narrow the call by passing specific "
        "file paths, a target path, or dataset names.]"
    )
    return text[:limit] + notice


def _insert_outside_root_notice(out: str, skipped: list[str]) -> str:
    """List walked symlinks that resolved outside the project root under
    ``Not checked`` (inside the receipt when present, otherwise appended)."""
    if not skipped:
        return out
    count = len(skipped)
    noun = "1 file" if count == 1 else f"{count} files"
    notice = f"{'Not checked':<13}{noun} outside the project root: {', '.join(skipped)}"
    lines = out.splitlines()
    receipt_idx: int | None = None
    for idx, ln in enumerate(lines):
        if ln == "TrueQuery receipt":
            receipt_idx = idx
            break
    if receipt_idx is not None:
        insert_at = len(lines)
        for idx in range(receipt_idx + 1, len(lines)):
            if lines[idx].startswith(("Not checked  ", "No contract  ")):
                insert_at = idx
                break
        lines.insert(insert_at, notice)
        return "\n".join(lines) + ("\n" if out.endswith("\n") else "")
    if not out.strip():
        return notice + "\n"
    sep = "" if out.endswith("\n") else "\n"
    return out + sep + notice + "\n"


def _run_cli_in_root(argv: list[str], real_root: str) -> tuple[int, str, str]:
    """Run ``truequery.cli.main(argv)`` in-process with cwd=``real_root``,
    capturing both stdout and stderr so nothing ever reaches the MCP stream
    and jailing walked files so symlinks pointing outside ``real_root`` are
    skipped and reported as not checked."""
    from truequery import cli, engine as E, keylookup, project as P

    skipped_outside: set[str] = set()
    orig_discover = P.discover
    orig_discover_aux = E.discover_aux
    orig_models_ymls = keylookup._models_ymls

    def _jailed_discover(paths: list[str]) -> list[str]:
        kept: list[str] = []
        for path in orig_discover(paths):
            if _is_in_root(path, real_root):
                kept.append(path)
            else:
                skipped_outside.add(_root_rel_link(path, real_root))
        return kept

    def _jailed_discover_aux(paths: list[str]) -> list[str]:
        kept: list[str] = []
        for path in orig_discover_aux(paths):
            if _is_in_root(path, real_root):
                kept.append(path)
            else:
                skipped_outside.add(_root_rel_link(path, real_root))
        return kept

    def _jailed_models_ymls(root: str) -> list[str]:
        return [
            path for path in orig_models_ymls(root)
            if _is_in_root(path, real_root)
        ]

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    old_cwd = os.getcwd()
    try:
        P.discover = _jailed_discover
        E.discover_aux = _jailed_discover_aux
        keylookup._models_ymls = _jailed_models_ymls
        os.chdir(real_root)
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            try:
                code = cli.main(argv)
            except SystemExit as exc:
                raw_code = exc.code
                code = raw_code if isinstance(raw_code, int) else 2
    finally:
        P.discover = orig_discover
        E.discover_aux = orig_discover_aux
        keylookup._models_ymls = orig_models_ymls
        os.chdir(old_cwd)
    out = _insert_outside_root_notice(buf_out.getvalue(), sorted(skipped_outside))
    return int(code), out, buf_err.getvalue()


class MCPServer:
    """Stateful/stateless MCP stdio JSON-RPC 2.0 server for TrueQuery."""

    def __init__(self, root: str | None = None,
                 stderr: TextIO | None = None,
                 max_output_chars: int = MAX_OUTPUT_CHARS,
                 max_line_bytes: int = MAX_LINE_BYTES) -> None:
        self.root = validate_root(root)
        self.stderr = stderr if stderr is not None else sys.stderr
        self.max_output_chars = max_output_chars
        self.max_line_bytes = max_line_bytes
        self.initialized = False
        self.protocol_version: str | None = None
        # Hook for tests to inject custom dispatchers without monkeypatching CLI.
        self._runner = _run_cli_in_root

    def _error(self, req_id: Any, code: int, message: str,
               data: Any = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def _ok(self, req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _meta_version(self, params: Any) -> str | None:
        if not isinstance(params, dict):
            return None
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            return None
        val = meta.get(META_PROTOCOL_KEY)
        return val if isinstance(val, str) else None

    def _resolve_active_version(
        self, req_id: Any, params: Any
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Determine the protocol version for ``tools/list`` and ``tools/call``.

        Returns ``(version, None)`` when allowed, or ``(None, error_frame)``
        when rejected (unsupported ``_meta`` version or not initialized).
        """
        meta_ver = self._meta_version(params)
        if meta_ver is not None:
            if meta_ver not in SUPPORTED_VERSIONS:
                return None, self._error(
                    req_id,
                    ERR_UNSUPPORTED_VERSION,
                    "Unsupported protocol version",
                    data={
                        "supported": list(SUPPORTED_VERSIONS),
                        "requested": meta_ver,
                    },
                )
            if meta_ver in STATELESS_VERSIONS:
                return meta_ver, None
            if not self.initialized:
                return None, self._error(
                    req_id,
                    ERR_NOT_INITIALIZED,
                    "Server not initialized: call initialize first",
                )
            return meta_ver, None
        if not self.initialized:
            return None, self._error(
                req_id,
                ERR_NOT_INITIALIZED,
                "Server not initialized: call initialize first (or use "
                "protocol 2026-07-28 with params._meta"
                "['io.modelcontextprotocol/protocolVersion'])",
            )
        return self.protocol_version or HANDSHAKE_VERSIONS[0], None

    def _tools_for_version(self, version: str) -> list[dict[str, Any]]:
        include_annotations = version in ANNOTATIONS_VERSIONS
        tools: list[dict[str, Any]] = []
        for spec in TOOL_SPECS:
            entry: dict[str, Any] = {
                "name": spec["name"],
                "description": spec["description"],
                "inputSchema": spec["inputSchema"],
            }
            if include_annotations:
                entry["annotations"] = dict(_READONLY_ANNOTATIONS)
            tools.append(entry)
        return tools

    def _build_argv(self, tool_name: str, arguments: Any) -> list[str]:
        if tool_name == "truequery_context":
            args = _validate_args_dict(arguments, frozenset({"target"}))
            argv = ["context"]
            if "target" in args and args["target"] is not None:
                rel = resolve_in_root(args["target"], self.root)
                argv += ["--target", rel]
            return argv

        if tool_name == "truequery_detect":
            args = _validate_args_dict(
                arguments, frozenset({"paths"}), required_keys=frozenset({"paths"})
            )
            paths = _validate_path_list(args["paths"], "paths", self.root,
                                        allow_empty=False)
            return ["detect", "--", *paths]

        if tool_name == "truequery_review":
            args = _validate_args_dict(arguments, frozenset({"paths", "data"}))
            argv = ["review"]
            if "data" in args:
                if _validate_bool(args["data"], "data"):
                    argv.append("--data")
            if "paths" in args and args["paths"] is not None:
                paths = _validate_path_list(args["paths"], "paths", self.root,
                                            allow_empty=True)
                if paths:
                    argv += ["--", *paths]
            return argv

        if tool_name == "truequery_rules":
            args = _validate_args_dict(arguments, frozenset({"slug", "all"}))
            argv = ["rules"]
            if "all" in args:
                if _validate_bool(args["all"], "all"):
                    argv.append("--all")
            if "slug" in args and args["slug"] is not None:
                argv.append(_validate_slug(args["slug"]))
            return argv

        if tool_name == "truequery_verify":
            args = _validate_args_dict(arguments, frozenset({"datasets"}))
            argv = ["verify"]
            if "datasets" in args and args["datasets"] is not None:
                datasets = _validate_datasets(args["datasets"])
                if datasets:
                    argv += ["--", *datasets]
            return argv

        raise ToolInputError(
            f"unknown tool {tool_name!r} "
            f"(available: {', '.join(sorted(TOOL_NAMES))})"
        )

    def _call_tool(self, tool_name: str, arguments: Any) -> dict[str, Any]:
        if tool_name not in TOOL_NAMES:
            return {
                "content": [{
                    "type": "text",
                    "text": (
                        f"unknown tool {tool_name!r}; available tools: "
                        f"{', '.join(sorted(TOOL_NAMES))}"
                    ),
                }],
                "isError": True,
            }
        try:
            argv = self._build_argv(tool_name, arguments)
        except ToolInputError as exc:
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }

        try:
            code, out, err = self._runner(argv, self.root)
        except Exception as exc:
            traceback.print_exc(file=self.stderr)
            self.stderr.flush()
            return {
                "content": [{
                    "type": "text",
                    "text": (
                        f"internal error running {tool_name}: "
                        f"{type(exc).__name__}: {exc} "
                        "(details written to stderr)"
                    ),
                }],
                "isError": True,
            }

        out = _adapt_mcp_output(tool_name, out, argv, self.root)
        header, is_error = _status_line(
            tool_name,
            code,
            self.root,
            out,
            data_requested=("--data" in argv),
        )
        parts: list[str] = [header]
        if tool_name != "truequery_rules" and not has_project_files(self.root):
            parts.append(
                f"Note: no project files (DATA.md, contracts/, dbt_project.yml, "
                f".sql, or .py) were found under {self.root}. If the client "
                "started the server in the wrong folder, pass --root <project-dir> "
                "to `truequery mcp`."
            )
        body_chunks = [chunk.rstrip() for chunk in (out, err) if chunk and chunk.strip()]
        if body_chunks:
            parts.append("\n".join(body_chunks))
        text = _cap_output("\n\n".join(parts), limit=self.max_output_chars)
        return {
            "content": [{"type": "text", "text": text}],
            "isError": is_error,
        }

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        """Process one decoded JSON value. Returns a JSON-RPC response dict,
        or ``None`` for notifications that expect no reply."""
        if isinstance(msg, list):
            return self._error(
                None,
                ERR_INVALID_REQUEST,
                "Invalid Request: JSON-RPC batch arrays are not supported",
            )
        if not isinstance(msg, dict):
            return self._error(
                None,
                ERR_INVALID_REQUEST,
                "Invalid Request: expected a JSON object",
            )

        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and (isinstance(req_id, bool)
                       or not isinstance(req_id, (str, int, type(None)))):
            return self._error(
                None,
                ERR_INVALID_REQUEST,
                "Invalid Request: 'id' must be a string, integer, or null",
            )

        method = msg.get("method")
        if msg.get("jsonrpc") != "2.0" or not isinstance(method, str):
            if not has_id:
                return None
            return self._error(
                req_id,
                ERR_INVALID_REQUEST,
                "Invalid Request: expected jsonrpc '2.0' and string 'method'",
            )

        params = msg.get("params")

        # Notifications (no "id"): never produce a response frame.
        if not has_id:
            return None

        if method == "initialize":
            if params is None:
                params = {}
            if not isinstance(params, dict):
                return self._error(
                    req_id, ERR_INVALID_PARAMS, "initialize params must be an object"
                )
            requested = params.get("protocolVersion")
            if not isinstance(requested, str) or not requested.strip():
                return self._error(
                    req_id,
                    ERR_INVALID_PARAMS,
                    "initialize params.protocolVersion must be a non-empty string",
                )
            negotiated = (
                requested if requested in HANDSHAKE_VERSIONS
                else HANDSHAKE_VERSIONS[0]
            )
            self.protocol_version = negotiated
            self.initialized = True
            return self._ok(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                },
            )

        if method == "server/discover":
            meta_ver = self._meta_version(params)
            if meta_ver is not None and meta_ver not in SUPPORTED_VERSIONS:
                return self._error(
                    req_id,
                    ERR_UNSUPPORTED_VERSION,
                    "Unsupported protocol version",
                    data={
                        "supported": list(SUPPORTED_VERSIONS),
                        "requested": meta_ver,
                    },
                )
            return self._ok(
                req_id,
                {
                    "resultType": "complete",
                    "supportedVersions": list(SUPPORTED_VERSIONS),
                    "capabilities": {"tools": {}},
                    "_meta": {
                        META_SERVER_INFO_KEY: {
                            "name": SERVER_NAME,
                            "version": __version__,
                        }
                    },
                },
            )

        if method == "ping":
            meta_ver = self._meta_version(params)
            if meta_ver is not None and meta_ver not in SUPPORTED_VERSIONS:
                return self._error(
                    req_id,
                    ERR_UNSUPPORTED_VERSION,
                    "Unsupported protocol version",
                    data={
                        "supported": list(SUPPORTED_VERSIONS),
                        "requested": meta_ver,
                    },
                )
            return self._ok(req_id, {})

        if method == "tools/list":
            version, err_frame = self._resolve_active_version(req_id, params)
            if err_frame is not None:
                return err_frame
            return self._ok(req_id, {"tools": self._tools_for_version(version)})

        if method == "tools/call":
            version, err_frame = self._resolve_active_version(req_id, params)
            if err_frame is not None:
                return err_frame
            if not isinstance(params, dict):
                return self._error(
                    req_id, ERR_INVALID_PARAMS, "tools/call params must be an object"
                )
            name = params.get("name")
            if not isinstance(name, str) or not name:
                return self._error(
                    req_id, ERR_INVALID_PARAMS, "tools/call params.name must be a string"
                )
            return self._ok(req_id, self._call_tool(name, params.get("arguments")))

        return self._error(
            req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}"
        )

    def _read_bounded_line(self, stream: BinaryIO) -> tuple[bytes | None, bool]:
        """Read one line up to ``max_line_bytes``.

        Returns ``(None, False)`` on EOF, ``(b"", True)`` when a line exceeds
        ``max_line_bytes`` (after draining up to the next newline), or
        ``(line_bytes, False)`` normally.
        """
        chunk = stream.readline(self.max_line_bytes + 1)
        if not chunk:
            return None, False
        if len(chunk) > self.max_line_bytes and not chunk.endswith(b"\n"):
            # Drain until newline or EOF so subsequent requests stay aligned.
            while True:
                rest = stream.readline(65536)
                if not rest or rest.endswith(b"\n"):
                    break
            return b"", True
        return chunk, False

    def serve(self, stdin: BinaryIO | None = None,
              stdout: BinaryIO | None = None) -> int:
        """Serve newline-delimited JSON-RPC 2.0 requests until EOF on stdin."""
        in_stream = stdin if stdin is not None else sys.stdin.buffer
        out_stream = stdout if stdout is not None else sys.stdout.buffer

        def _write_frame(frame: dict[str, Any]) -> None:
            raw = (
                json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            out_stream.write(raw)
            out_stream.flush()

        saved_stdout = sys.stdout
        sys.stdout = self.stderr
        try:
            while True:
                raw_line, oversized = self._read_bounded_line(in_stream)
                if raw_line is None:
                    return 0
                if oversized:
                    _write_frame(
                        self._error(
                            None,
                            ERR_INVALID_REQUEST,
                            f"Invalid Request: line exceeds maximum size "
                            f"({self.max_line_bytes:,} bytes)",
                        )
                    )
                    continue
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    text = stripped.decode("utf-8")
                except UnicodeDecodeError:
                    _write_frame(
                        self._error(
                            None,
                            ERR_PARSE,
                            "Parse error: request is not valid UTF-8",
                        )
                    )
                    continue
                try:
                    msg = json.loads(text)
                except ValueError:
                    _write_frame(
                        self._error(
                            None, ERR_PARSE, "Parse error: invalid JSON"
                        )
                    )
                    continue
                response = self.handle_message(msg)
                if response is not None:
                    _write_frame(response)
        finally:
            sys.stdout = saved_stdout


# ---------------------------------------------------------------------------
# --print-config snippets (taken from each client's official docs)
# ---------------------------------------------------------------------------


def _uvx_args(extra: list[str] | None = None) -> list[str]:
    return ["--from", f"truequery=={__version__}", "truequery", "mcp", *(extra or [])]


def _pip_args(extra: list[str] | None = None) -> list[str]:
    return ["mcp", *(extra or [])]


def format_client_config(client: str) -> str:
    """Return the copy-paste MCP configuration snippet for ``client``.

    Never writes or modifies any file on disk. Pins the running engine version
    in the ``uvx`` command so pre-release versions (e.g. ``0.3.0b1``) resolve
    instead of falling back to an older stable release.
    """
    raw_key = client.strip().lower()
    alias_note: str | None = None
    if raw_key in CLIENT_ALIASES:
        key = CLIENT_ALIASES[raw_key]
        alias_note = (
            f"# Note: Antigravity (CLI: agy) replaced Gemini CLI; "
            f"'{raw_key}' is an alias for '{key}'."
        )
    else:
        key = raw_key
    if key not in CLIENT_DOCS:
        raise ValueError(
            f"unknown client {client!r} (choose one of: {', '.join(CLIENTS)})"
        )
    meta = CLIENT_DOCS[key]
    doc_url = meta["url"]

    if key == "claude":
        uvx_cmd = " ".join(["uvx", *_uvx_args()])
        pip_cmd = "truequery mcp"
        block_uvx = json.dumps(
            {"mcpServers": {"truequery": {"command": "uvx", "args": _uvx_args()}}},
            indent=2,
        )
        block_pip = json.dumps(
            {"mcpServers": {"truequery": {"command": "truequery", "args": _pip_args()}}},
            indent=2,
        )
        return "\n".join([
            f"# {meta['label']} MCP config (docs: {doc_url})",
            "# Note: if you already use the TrueQuery Claude Code plugin, you don't need MCP too.",
            "# CLI (adds to local/project scope; add --scope user for user scope):",
            f"claude mcp add --transport stdio truequery -- {uvx_cmd}",
            "# Or if installed with pip:",
            f"claude mcp add --transport stdio truequery -- {pip_cmd}",
            "#",
            "# Or paste into project `.mcp.json` (or user `~/.claude.json`):",
            "# Uses the folder Claude Code starts the server in (pass --root <dir> if needed).",
            block_uvx,
            "# Or with pip-installed `truequery`:",
            block_pip,
        ])

    if key == "cursor":
        block_uvx = json.dumps(
            {
                "mcpServers": {
                    "truequery": {
                        "type": "stdio",
                        "command": "uvx",
                        "args": _uvx_args(["--root", "${workspaceFolder}"]),
                    }
                }
            },
            indent=2,
        )
        block_pip = json.dumps(
            {
                "mcpServers": {
                    "truequery": {
                        "type": "stdio",
                        "command": "truequery",
                        "args": _pip_args(["--root", "${workspaceFolder}"]),
                    }
                }
            },
            indent=2,
        )
        return "\n".join([
            f"# {meta['label']} MCP config (docs: {doc_url})",
            "# Project scope: `.cursor/mcp.json` · User scope: `~/.cursor/mcp.json`",
            block_uvx,
            "# Or if installed with pip:",
            block_pip,
        ])

    if key == "vscode":
        block_uvx = json.dumps(
            {
                "servers": {
                    "truequery": {
                        "type": "stdio",
                        "command": "uvx",
                        "args": _uvx_args(["--root", "${workspaceFolder}"]),
                    }
                }
            },
            indent=2,
        )
        block_pip = json.dumps(
            {
                "servers": {
                    "truequery": {
                        "type": "stdio",
                        "command": "truequery",
                        "args": _pip_args(["--root", "${workspaceFolder}"]),
                    }
                }
            },
            indent=2,
        )
        return "\n".join([
            f"# {meta['label']} MCP config (docs: {doc_url})",
            "# Workspace scope: `.vscode/mcp.json` (uses top-level `servers`).",
            "# VS Code user scope: run `MCP: Open User Configuration` to open your profile's `mcp.json` (uses `servers`).",
            "# GitHub Copilot CLI (user-wide): `~/.copilot/mcp-config.json` (uses top-level `mcpServers` instead of `servers`).",
            block_uvx,
            "# Or if installed with pip:",
            block_pip,
        ])

    if key == "codex":
        uvx_list = ", ".join(json.dumps(a) for a in _uvx_args())
        pip_list = ", ".join(json.dumps(a) for a in _pip_args())
        uvx_cli = " ".join(["uvx", *_uvx_args()])
        return "\n".join([
            f"# {meta['label']} MCP config (docs: {doc_url})",
            "# Project scope: `.codex/config.toml` · User scope: `~/.codex/config.toml`",
            "# Uses the folder Codex starts the server in (pass `--root <dir>` if needed).",
            f"# CLI alternative: codex mcp add truequery -- {uvx_cli}",
            "[mcp_servers.truequery]",
            'command = "uvx"',
            f"args = [{uvx_list}]",
            "",
            "# Or if installed with pip:",
            "# [mcp_servers.truequery]",
            '# command = "truequery"',
            f"# args = [{pip_list}]",
        ])

    if key == "antigravity":
        block_uvx = json.dumps(
            {"mcpServers": {"truequery": {"command": "uvx", "args": _uvx_args()}}},
            indent=2,
        )
        block_pip = json.dumps(
            {"mcpServers": {"truequery": {"command": "truequery", "args": _pip_args()}}},
            indent=2,
        )
        lines = [
            f"# {meta['label']} MCP config (docs: {doc_url})",
            "# Workspace scope: `.agents/mcp_config.json` · Global scope: `~/.gemini/config/mcp_config.json`",
            "# Uses the folder Antigravity starts the server in (pass `--root <dir>` if needed).",
            block_uvx,
            "# Or if installed with pip:",
            block_pip,
        ]
        if alias_note is not None:
            lines.insert(0, alias_note)
        return "\n".join(lines)

    # windsurf
    block_uvx = json.dumps(
        {"mcpServers": {"truequery": {"command": "uvx", "args": _uvx_args()}}},
        indent=2,
    )
    block_pip = json.dumps(
        {"mcpServers": {"truequery": {"command": "truequery", "args": _pip_args()}}},
        indent=2,
    )
    return "\n".join([
        f"# {meta['label']} MCP config (docs: {doc_url})",
        "# User scope: `~/.codeium/windsurf/mcp_config.json` (Windows: `%USERPROFILE%\\.codeium\\windsurf\\mcp_config.json`)",
        "# Uses the folder Windsurf starts the server in (pass `--root <dir>` if needed).",
        block_uvx,
        "# Or if installed with pip:",
        block_pip,
    ])
