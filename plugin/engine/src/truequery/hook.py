"""Hook adapter: immediate + Stop tiers, session state, triage protocol.

Reads one hook-event JSON object on stdin, runs the same engine and
reporters as the CLI, and prints the harness envelope on stdout.
Claude Code, Codex and Muse. Never breaks the user session: unexpected
input is a silent no-op (exit 0). No edit is ever refused; at the end
of a turn, new findings are handed back to the agent once (Claude:
additionalContext; Codex and Muse: decision "block").

Routing: a PostToolUse event runs the immediate tier (rules with
tier == immediate in the registry) over the edited SQL files and
Python files with SQL inside or that import pandas; a Stop
event runs the full enabled set over every file touched this session,
deduplicated, with baseline attribution. Session state lives in
.truequery/session.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time

from truequery import engine as E
from truequery import project as P
from truequery import report as RP
from truequery import safewrite
from truequery import settings as S
from truequery import shellarg as SA
from truequery.words import plural
from truequery.analyzers import pandas_checks
from truequery.analyzers import sql as analyzer
from truequery.engine import run
from truequery.extractors import python_sql
from truequery import projectread as PR

TIMEOUT_SECONDS = 10
MAX_FINDING_LINES = 20
MAX_CHAIN = 2
SESSION_NAME = "session.json"


def read_stdin(timeout: float = 5.0) -> str:
    """Read stdin with a timeout; empty string when nothing arrives.
    Windows can't select() on pipes; harnesses always pipe the event and
    close stdin, so a plain read is safe there."""
    if sys.platform == "win32":
        try:
            return sys.stdin.read()
        except Exception:
            return ""
    try:
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
    except Exception:
        return ""
    if not ready:
        return ""
    try:
        return sys.stdin.read()
    except Exception:
        return ""


MUSE_TOOLS = frozenset({"edit_file", "write_file", "multi_edit", "bash"})


def _exe_name(path: str) -> str:
    """`truequery` for /x/truequery, C:\\x\\truequery.exe or TRUEQUERY.EXE."""
    name = os.path.basename(path).lower()
    return name[:-4] if name.endswith(".exe") else name


def _quoted(path: str) -> str:
    # A path with a space (C:\\Program Files, Application Support) must be
    # quoted, or the hook command splits at the space.
    return f'"{path}"' if any(c.isspace() for c in path) else path


def _hook_command(harness: str) -> str:
    """Absolute path of the checker, so the hook works even when the
    harness runs hooks with a PATH that lacks the install dir. A checker in
    uv's cache (uvx, `uv run --with`) can be removed by `uv cache prune`:
    then the hook is the uvx command, which uv starts again as needed."""
    from truequery.datasetup import _in_uv_cache
    if _in_uv_cache(sys.prefix):
        return _uvx_hook_command(harness)
    argv0 = sys.argv[0] if sys.argv else ""
    if os.path.isabs(argv0) and _exe_name(argv0) in ("tq", "truequery"):
        path = argv0  # running now
    else:
        # `truequery`, not `tq`: other tools ship a `tq` too.
        found = shutil.which("truequery")
        path = found if found and os.path.isabs(found) else None
    if path is None:
        return f"truequery hook --harness {harness}"
    if _in_uv_cache(path):
        return _uvx_hook_command(harness)
    return f"{_quoted(path)} hook --harness {harness}"


def _uvx_hook_command(harness: str) -> str:
    # As the Codex package's hooks.json has it, plus --quiet: after
    # `uv cache prune`, uv's "Installed N packages" would reach the agent.
    from truequery import __version__
    return (f"uvx --quiet --from truequery=={__version__} truequery hook "
            f"--harness {harness}")


def _plugin_launcher() -> bool:
    """True when this `truequery` runs from the plugin's launcher, in an
    environment uv builds for the one command and removes after it."""
    return os.environ.get("TRUEQUERY_LAUNCHER") == "plugin"


def _plugin_launcher_text(args) -> str:
    from truequery import __version__
    again = "truequery install" + (
        f" --harness {args.harness}" if args.harness != "auto" else "") + (
        " --scope global" if args.scope == "global" else "")
    return ("truequery install: this truequery runs from the TrueQuery "
            "plugin's launcher, in a temporary environment that is gone after "
            "the command, so hooks written with its path would never run. "
            "Nothing was changed. Install TrueQuery once with "
            f"`uv tool install truequery=={__version__}` or "
            f"`pip install truequery=={__version__}`, then run `{again}`; or "
            f"run `uvx --from truequery=={__version__} {again}`, which writes "
            "hooks that start TrueQuery through uvx.")


def detect_harness(payload: dict) -> str:
    """Muse sets MUSE_SESSION_ID for every hook it runs (its own tools are
    edit_file/write_file/multi_edit/bash); apply_patch payloads are
    Codex; anything else is Claude."""
    if os.environ.get("MUSE_SESSION_ID"):
        return "muse"
    tool_name = payload.get("tool_name", payload.get("toolName", ""))
    if isinstance(tool_name, str) and tool_name == "apply_patch":
        return "codex"
    if isinstance(tool_name, str) and tool_name in MUSE_TOOLS:
        return "muse"
    return "claude"


def session_key(harness: str, payload: dict) -> str | None:
    """The id that ties a session's events together. Muse's helper agents
    (its reminder agent) fire hook events under their own session id, but
    MUSE_SESSION_ID always names the user's session, so Muse uses that."""
    if harness == "muse":
        env_id = os.environ.get("MUSE_SESSION_ID")
        if env_id:
            return env_id
    session_id = payload.get("session_id")
    return session_id if isinstance(session_id, str) else None


def detect_event(payload: dict) -> str:
    """PostToolUse (immediate), Stop or SessionStart (baselines only).
    Anything else means immediate."""
    event = payload.get("hook_event_name", payload.get("hookEventName", ""))
    if isinstance(event, str) and event.lower() == "stop":
        return "stop"
    if isinstance(event, str) and event.lower() == "sessionstart":
        return "session_start"
    return "post"


def extract_paths(payload: dict) -> list[str]:
    """Edited file paths from a PostToolUse-style payload."""
    tool_input = payload.get("tool_input", payload.get("toolArgs", {}))
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            tool_input = {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    direct = tool_input.get("file_path", tool_input.get("filePath"))
    if direct:
        return [direct]
    # Muse edit_file/write_file carry the path as `path`.
    direct = tool_input.get("path")
    if direct:
        return [direct]
    files = tool_input.get("file_paths", tool_input.get("filePaths"))
    if isinstance(files, list) and all(isinstance(f, str) for f in files):
        return files
    tool_name = payload.get("tool_name", payload.get("toolName", ""))
    if tool_name in SHELL_TOOLS:
        workdir = tool_input.get("workdir")
        return _paths_from_shell(tool_input.get("command", ""),
                                 workdir if isinstance(workdir, str) else None)
    for key in ("command", "patch", "input"):
        paths = _paths_from_command(tool_input.get(key, ""))
        if paths:
            return paths
    return []


def _paths_from_command(command) -> list[str]:
    """File paths from a Codex edit-tool `command` patch body.

    Verified from the Codex hooks docs: edit tools expose the patch as
    `${tool_input.command}`. The exact patch dialect is not documented,
    so accept every common shape: `*** Update/Add File: <path>`,
    unified-diff `+++ b/<path>` headers, and bare `+++ <path>`.
    `command` may also arrive as a list of strings.
    """
    if isinstance(command, list):
        command = "\n".join(str(part) for part in command)
    if not isinstance(command, str) or not command:
        return []
    paths = []
    for line in command.splitlines():
        match = re.match(r"\*\*\*\s+(?:Update|Add) File:\s*(\S+)", line)
        if match:
            paths.append(match.group(1))
            continue
        match = re.match(r"\+\+\+\s+(?:b/)?(\S+)", line)
        if match and match.group(1) != "/dev/null":
            paths.append(match.group(1))
    return paths


# Shell tools whose command may write a file: Muse's `bash` and Claude
# Code's `Bash` (the plugin's PostToolUse matcher fires on both).
SHELL_TOOLS = frozenset({"bash", "Bash"})

# `> f`, `>> f`, `1> f`, `&> f` (not `2>`, `>&2` or `<`), and `tee [-a] f`.
_REDIRECT = re.compile(
    r"""(?:^|[^0-9&<>])(?:1|&)?>>?\s*(?!&)(?:'([^']+)'|"([^"]+)"|([^\s;|&<>()'"]+))""")
_TEE = re.compile(r"""\btee\s+((?:-[a-z-]+\s+)*)((?:[^\s;|&<>()]+\s*)+)""")


def _paths_from_shell(command, workdir=None) -> list[str]:
    """Files a shell command writes by redirect or tee (`cat > q.sql <<EOF`,
    `printf ... >> q.sql`, `... | tee q.sql`). Relative paths resolve
    against the tool's workdir when it gives one. Other writes (cp, mv,
    sed -i) aren't read; the end-of-turn pass covers files edited with
    the edit tools."""
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    if not isinstance(command, str) or not command:
        return []
    found = []
    for match in _REDIRECT.finditer(command):
        found.append(next(g for g in match.groups() if g))
    for match in _TEE.finditer(command):
        found.extend(match.group(2).split())
    paths = []
    for path in found:
        if path == "/dev/null" or path.startswith("$"):
            continue
        if workdir and not os.path.isabs(path):
            path = os.path.join(workdir, path)
        if path not in paths:
            paths.append(path)
    return paths


is_sql_path = P.is_sql_path


def _shell_command(payload: dict) -> tuple[str, str | None] | None:
    """(command, workdir) of a shell tool's payload, else None."""
    if payload.get("tool_name", payload.get("toolName", "")) not in SHELL_TOOLS:
        return None
    tool_input = payload.get("tool_input", payload.get("toolArgs", {}))
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return None
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    if not isinstance(command, str):
        return None
    workdir = tool_input.get("workdir")
    return command, workdir if isinstance(workdir, str) else None


_RUNS_SQL = re.compile(r"(?<![\w.-])(sqlite3|duckdb)(?![\w-])")


def _may_run_sql(payload: dict, root: str) -> bool:
    """A shell command naming sqlite3 or duckdb, with hook_result_checks
    on (DATA.md or the user config). A broken config counts as off here.
    Never loads the session."""
    shell = _shell_command(payload)
    if shell is None or not _RUNS_SQL.search(shell[0]):
        return False
    try:
        cfg = P.load_config(root)
        return bool(cfg) and S.effective(project=cfg).hook_result_checks
    except P.ConfigError:
        return False


def _has_python_sql(path: str) -> bool:
    """A .py file holding SQL fragments or importing pandas (checked
    like a SQL edit)."""
    try:
        text = PR.read_text(path, limit=E.MAX_FILE_BYTES)
    except (OSError, UnicodeDecodeError):
        return False
    return (pandas_checks.imports_pandas(text)
            or python_sql.has_embedded_sql(text))


def is_checked_path(path: str, root: str) -> bool:
    """SQL files, and .py files with SQL inside or that import pandas;
    anything else is a silent no-op for the hook."""
    if is_sql_path(path):
        return True
    if not path.lower().endswith(".py"):
        return False
    full = path if os.path.isabs(path) else os.path.join(root, path)
    return _has_python_sql(full)


# -- session state ------------------------------------------------------------
def _session_path(root: str) -> str:
    return os.path.join(root, ".truequery", SESSION_NAME)


# Session fields and their types. Anything else on disk (an older
# version, a hand edit, a torn write) is reset, never trusted: a bad
# field must not silence the hook for good.
SESSION_FIELDS = {"session_id": (str, type(None)), "touched": list,
                  "reported": list, "blocked": list, "clean_acked": list,
                  "chain": int, "config_fp": (str, type(None)),
                  "config_version": (str, type(None)),
                  "config_error": (str, type(None)),
                  "version_noted": (str, type(None)),
                  "contracts_fp": (dict, type(None)),
                  "contracts_watch": list,
                  "contracts_changed": list,
                  "result_checks": dict, "result_said": list,
                  "result_skipped": dict,
                  "declared_base": (dict, type(None)),
                  "declared_edits": list,
                  "user_config_base": (dict, type(None)),
                  "pending_notes": list}


def _fresh_session(session_id=None) -> dict:
    return {"session_id": session_id, "touched": [], "reported": [],
            "blocked": [], "clean_acked": [], "chain": 0,
            "config_fp": None, "config_version": None, "config_error": None,
            "version_noted": None,
            "contracts_fp": None, "contracts_watch": [],
            "contracts_changed": [], "result_checks": {}, "result_said": [],
            "result_skipped": {}, "declared_base": None, "declared_edits": [],
            "user_config_base": None, "pending_notes": []}


def load_session(root: str, session_id: str | None = None) -> dict:
    """Session state for this harness session. A new session_id starts
    fresh, so findings said in yesterday's session are said again."""
    try:
        with PR.open_text(_session_path(root)) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if session_id is not None and data.get("session_id") != session_id:
        return _fresh_session(session_id)
    session = _fresh_session(session_id)
    for name, kinds in SESSION_FIELDS.items():
        value = data.get(name)
        if isinstance(value, kinds) and not isinstance(value, bool):
            session[name] = value
    session["touched"] = [p for p in session["touched"] if isinstance(p, str)]
    session["clean_acked"] = [p for p in session["clean_acked"]
                              if isinstance(p, str)]
    session["reported"] = [e for e in session["reported"]
                           if isinstance(e, dict) and isinstance(e.get("key"), str)]
    session["blocked"] = [e for e in session["blocked"]
                          if isinstance(e, list) and len(e) == 2]
    session["contracts_changed"] = [
        p for p in session["contracts_changed"] if isinstance(p, str)
    ]
    session["result_checks"] = {
        k: v for k, v in session["result_checks"].items()
        if isinstance(k, str) and isinstance(v, dict)}
    session["result_said"] = [s for s in session["result_said"]
                              if isinstance(s, str)]
    session["result_skipped"] = {
        k: v for k, v in session["result_skipped"].items()
        if isinstance(k, str) and isinstance(v, dict)}
    if isinstance(session["contracts_fp"], dict):
        session["contracts_fp"] = {
            str(k): str(v) for k, v in session["contracts_fp"].items()
            if isinstance(k, str) and isinstance(v, str)
        }
    if isinstance(session["declared_base"], dict):
        session["declared_base"] = {
            k: v for k, v in session["declared_base"].items()
            if isinstance(k, str) and isinstance(v, str)}
    session["declared_edits"] = [p for p in session["declared_edits"]
                                 if isinstance(p, str)]
    session["user_config_base"] = _user_config_base(data)
    session["pending_notes"] = [n for n in session["pending_notes"]
                                if n in ("record_missing", "record_older")]
    return session


# -- declarations and waivers changed during a session --------------------------
IGNORES_REL = ".truequery/ignores.json"


def declared_state(root: str) -> dict[str, str]:
    """{path: sha256} of the files that declare or waive findings: the
    root's contracts/*.yaml and metrics/*.yaml (what the result checks
    read) and .truequery/ignores.json."""
    state = P.contracts_fingerprint(root, ("contracts", "metrics"))
    try:
        with PR.open_bytes(os.path.join(root, ".truequery",
                                        "ignores.json")) as handle:
            state[IGNORES_REL] = hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        pass
    return state


def record_declared_baseline(root: str, session: dict, edited=()) -> None:
    """At a session's first hook event, keep the state of contracts/,
    metrics/ and ignores.json to compare the receipt with (never
    overwritten during the session). Files this very event edited count
    as changed: their state before the edit is gone."""
    if isinstance(session.get("declared_base"), dict):
        return
    session["declared_base"] = declared_state(root)
    session["declared_edits"] = sorted(set(edited))


DECLARED_PATHS = ("contracts", "metrics", IGNORES_REL)


# -- the user config changed during a session ------------------------------------
def record_user_config_baseline(session: dict, edited: bool = False) -> None:
    """At a session's first hook event, keep the user config's fingerprint
    (S.user_config_state: hashes and top-level key names, never its text)
    to compare the receipt with; never overwritten during the session. An
    edit of the config by this very event counts as a change: its state
    before the edit is gone."""
    if isinstance(session.get("user_config_base"), dict):
        return
    state = S.user_config_state()
    if edited:
        state["edited"] = True
    session["user_config_base"] = state


def _user_config_base(data) -> dict | None:
    """The baseline in a session.json's data: None when there is none; a
    record that isn't one user_config_state() makes (changed or damaged)
    becomes S.BROKEN_BASELINE, so it is said, never silently dropped."""
    base = data.get("user_config_base") if isinstance(data, dict) else None
    if base is None:
        return None
    return base if S.valid_user_config_state(base) else dict(
        S.BROKEN_BASELINE)


_SHELL_VARS = re.compile(r"\$(?:\{(HOME|XDG_CONFIG_HOME)\}|(HOME|XDG_CONFIG_HOME)\b)")


def is_user_config_path(path: str, root: str) -> bool:
    """`path` (as a tool gave it: absolute, ~, $HOME or $XDG_CONFIG_HOME,
    or relative to the root) is the user config, links resolved."""
    if not isinstance(path, str) or not path or "\0" in path:
        return False
    try:
        full = _SHELL_VARS.sub(lambda m: os.environ.get(
            m.group(1) or m.group(2)) or m.group(0), path)
        full = os.path.expanduser(full)
        if not os.path.isabs(full):
            full = os.path.join(root, full)
        return (os.path.normcase(os.path.realpath(full))
                == os.path.normcase(os.path.realpath(S.user_config_path())))
    except (OSError, ValueError):
        return False


def _shell_write_targets(payload: dict) -> list[str]:
    """Every file a shell tool's command writes by redirect or tee, as
    written (with `$HOME`-style paths, which _paths_from_shell skips)."""
    shell = _shell_command(payload)
    if shell is None:
        return []
    command = shell[0]
    found = [next(g for g in m.groups() if g)
             for m in _REDIRECT.finditer(command)]
    for m in _TEE.finditer(command):
        found.extend(m.group(2).split())
    return found


def user_config_change(session: dict | None) -> dict | None:
    """S.user_config_changes between the session's baseline and the user
    config now; None with no baseline (no hook session: nothing to compare
    with, and the config has no git history to guess from)."""
    base = (session or {}).get("user_config_base")
    if base is None:
        return None
    return S.user_config_changes(base, S.user_config_state())


def session_user_config_change(root: str) -> dict | None:
    """user_config_change against the last agent session's baseline, read
    from session.json (for review, verify --query and MCP)."""
    try:
        with PR.open_text(_session_path(root)) as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None
    base = _user_config_base(data)
    if base is None:
        return None
    return S.user_config_changes(base, S.user_config_state())


# -- a marker outside the project: the session's record must stay there ----------
# The baselines live in the project's .truequery/session.json, which the agent
# can write. When a session takes them, the hook also writes a small marker in
# the user's cache folder (session id, a hash of the project's path, the time;
# never config text or values). A record found missing or emptied while its
# marker is there is said ("baseline missing"), never taken again in silence.
MARKER_MAX_AGE = 7 * 24 * 3600
_MARKER_NAME = re.compile(r"[0-9a-f]{32}\.json")


def _marker_dir() -> str:
    base = S.cache_base()
    if base is None:
        raise OSError("no cache folder")
    return os.path.join(base, "truequery", "sessions")


def _project_hash(root: str) -> str:
    return hashlib.sha256(os.path.normcase(os.path.realpath(root)).encode(
        "utf-8", "replace")).hexdigest()


def _marker_path(root: str) -> str:
    return os.path.join(_marker_dir(), _project_hash(root)[:32] + ".json")


def read_marker(root: str) -> dict | None:
    """This project's marker, when it is there, under 7 days old and well
    formed; None otherwise. Never through a link (folders checked, the file
    opened with O_NOFOLLOW), never blocks."""
    try:
        base = S.cache_base()
        path = safewrite.check(base, _marker_path(root))
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
    except (OSError, ValueError):
        return None
    try:
        import stat as _stat
        info = os.fstat(fd)
        if not _stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            return None
        if time.time() - info.st_mtime > MARKER_MAX_AGE:
            return None
        data = json.loads(os.read(fd, 4096).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    if not isinstance(data, dict) or data.get("project") != _project_hash(root):
        return None
    if not isinstance(data.get("session_id"), (str, type(None))):
        return None
    return data


def write_marker(root: str, session_id: str | None) -> None:
    """Write this project's marker (atomic, never through a link: a linked
    truequery/ or sessions/ folder in the cache is refused), then remove
    markers older than 7 days. Called once per session, when the session's
    baselines are taken."""
    from datetime import datetime, timezone
    try:
        base = S.cache_base()
        folder = _marker_dir()
        os.makedirs(base, exist_ok=True)
        safewrite.makedirs(base, folder)
        safewrite.replace_text(base, _marker_path(root), json.dumps({
            "version": 1, "session_id": session_id,
            "project": _project_hash(root),
            "written": datetime.now(timezone.utc).replace(
                microsecond=0).isoformat()}, sort_keys=True))
    except (OSError, ValueError):
        return
    prune_markers()


def prune_markers(now: float | None = None) -> int:
    """Remove markers (and temp files) older than 7 days; returns how many.
    Only names this module writes; a link is removed, never followed. Where
    the OS allows, the folder is opened once without following a link and
    everything is done relative to it, so a folder swapped for a link
    meanwhile can't redirect the removals."""
    now = time.time() if now is None else now
    try:
        base = S.cache_base()
        folder = _marker_dir()
        safewrite.check(base, folder)
    except (OSError, ValueError):
        return 0
    flags = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    use_fd = bool(flags and os.listdir in os.supports_fd
                  and os.unlink in os.supports_dir_fd
                  and os.stat in os.supports_dir_fd
                  and os.stat in os.supports_follow_symlinks)
    dir_fd = None
    try:
        if use_fd:
            dir_fd = os.open(folder, os.O_RDONLY | flags)
            names = os.listdir(dir_fd)
        else:
            names = os.listdir(folder)
    except OSError:
        if dir_fd is not None:
            os.close(dir_fd)
        return 0
    removed = 0
    try:
        for name in names:
            if not (_MARKER_NAME.fullmatch(name) or (
                    name.endswith(".tmp") and _MARKER_NAME.fullmatch(
                        name.split(".json.", 1)[0] + ".json"))):
                continue
            try:
                if dir_fd is not None:
                    age = now - os.stat(name, dir_fd=dir_fd,
                                        follow_symlinks=False).st_mtime
                    if age > MARKER_MAX_AGE:
                        os.unlink(name, dir_fd=dir_fd)
                        removed += 1
                else:
                    path = os.path.join(folder, name)
                    if now - os.lstat(path).st_mtime > MARKER_MAX_AGE:
                        os.unlink(path)
                        removed += 1
            except OSError:
                continue
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    return removed


def _record_missing(session: dict | None) -> bool:
    """A baseline is missing or emptied from the session's record."""
    session = session or {}
    return not (isinstance(session.get("declared_base"), dict)
                and isinstance(session.get("user_config_base"), dict))


def _read_record(root: str):
    """session.json's data (any JSON), or None when absent or unreadable."""
    try:
        with PR.open_text(_session_path(root)) as handle:
            return json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None


def record_state(data, marker: dict | None) -> str | None:
    """None when there is nothing to say: no marker, the record holds its
    baselines, or it belongs to another session than the marker's (a new
    session that hasn't taken its own yet). "older": the record has no
    baselines and no writer stamp, so an older TrueQuery rewrote it (or
    someone removed the stamp). "missing": absent, unreadable, emptied, or
    a baseline nulled. Both ids must be strings to tell sessions apart."""
    if not marker or not isinstance(marker.get("session_id"), str):
        return None
    if not isinstance(data, dict):
        return "missing"
    if not _record_missing(data):
        return None
    sid = data.get("session_id")
    if isinstance(sid, str) and sid != marker["session_id"]:
        return None
    return "missing" if WRITER_KEY in data or not data else "older"


def baselines_lost(root: str, session: dict) -> str | None:
    """For the hook: record_state of this session's record, or None. Only
    when the hook's own session id is the marker's (the same session)."""
    if not _record_missing(session):
        return None
    marker = read_marker(root)
    sid = session.get("session_id")
    if not (marker and isinstance(sid, str)
            and marker.get("session_id") == sid):
        return None
    data = _read_record(root)
    if isinstance(data, dict) and data.get("session_id") not in (None, sid):
        data = None   # another session's record: ours is gone
    return record_state(data if data is not None else {"session_id": sid,
                                                       WRITER_KEY: "-"},
                        marker)


def session_record_missing(root: str) -> str | None:
    """For review, verify --query and MCP: record_state of the project's
    record against its marker ("missing", "older" or None)."""
    marker = read_marker(root)
    if marker is None:
        return None
    return record_state(_read_record(root), marker)


def _write_marker_quietly(root: str, session: dict) -> None:
    try:
        write_marker(root, session.get("session_id"))
    except Exception:  # noqa: BLE001 - never break the session
        pass


def record_missing_note(session: dict, state: str) -> str | None:
    """The end-of-turn line when the record is missing or was rewritten by
    an older TrueQuery; said once."""
    from truequery import __version__
    said = session.setdefault("result_said", [])
    if f"record_{state}" in said:
        return None
    said.append(f"record_{state}")
    if state == "older":
        return ("[TrueQuery] .truequery/session.json was rewritten without "
                "TrueQuery's own stamp and lost its record of the user's "
                "TrueQuery config (an older TrueQuery does this, such as an "
                "MCP server pinned to an older version or an older "
                "`truequery` on PATH), so changes to that config before now "
                "can't be checked; a new record starts now. Tell the user, "
                "and ask them to check any such changes themselves and to "
                f"update every TrueQuery they use to {__version__}; never "
                "change .truequery/session.json yourself.")
    return ("[TrueQuery] .truequery/session.json, which TrueQuery wrote "
            "earlier in this session, is missing or emptied, so changes to "
            "the user's TrueQuery config can't be checked, and changes to "
            "contracts, metrics and ignores only against git's last commit, "
            "if any. Tell the user and ask them to check any such changes "
            "themselves; never change .truequery/session.json yourself.")


def user_config_note(session: dict, change: dict | None) -> str | None:
    """The end-of-turn line on the user config, said once per distinct
    change; None when nothing changed or it was said."""
    text = RP.user_config_text(change, whose="the user's TrueQuery config",
                               since="since this session started")
    if not text:
        return None
    said = session.setdefault("result_said", [])
    if f"userconfig\0{text}" in said:
        return None
    said.append(f"userconfig\0{text}")
    return f"[TrueQuery] {text} {RP.user_config_ask(change, who='agent')}"


def _declared_path(rel: str) -> bool:
    if rel == IGNORES_REL:
        return True
    top = rel.split("/", 1)[0]
    return (top in ("contracts", "metrics") and rel.count("/") == 1
            and rel.lower().endswith((".yaml", ".yml")))


def git_declared_changes(root: str) -> list[tuple[str, str]]:
    """[(path, "changed" | "deleted" | "new" | "renamed from <old>")] for
    the root's contracts/*.yaml, metrics/*.yaml and .truequery/ignores.json
    that differ from git's HEAD (staged or not) or aren't tracked yet.
    Local git only, read-only, short timeout; [] outside a git work tree
    or without git."""
    prefix = _git(root, "rev-parse", "--show-prefix", timeout=5)
    if prefix is None:
        return []
    prefix = prefix.strip()
    raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all",
               "--", *DECLARED_PATHS, timeout=5)
    if raw is None:
        return []
    out: dict[str, str] = {}
    items = raw.split("\0")
    i = 0
    while i < len(items):
        item = items[i]
        i += 1
        if len(item) < 4:
            continue
        code, path = item[:2], item[3:]
        old = None
        if "R" in code or "C" in code:
            old = items[i] if i < len(items) else None
            i += 1
        if not path.startswith(prefix):
            continue
        rel = path[len(prefix):]
        if not _declared_path(rel):
            continue
        if code == "??" or "A" in code:
            how = "new"
        elif "D" in code:
            how = "deleted"
        elif old is not None and old.startswith(prefix):
            how = f"renamed from {old[len(prefix):]}"
        else:
            how = "changed"
        out[rel] = how
    return sorted(out.items())


def declared_changes(root: str) -> dict:
    """{"git": [...], "session": [...]}: what changed in the files that
    declare or waive findings, against git's HEAD and since the agent
    session's first hook event. A file in both is listed once, under
    session."""
    session = session_declared_changes(root)
    in_session = {p for p, _ in session}
    git = [(p, how) for p, how in git_declared_changes(root)
           if p not in in_session]
    return {"git": git, "session": session}


def declared_change_paths(root: str) -> set[str]:
    changes = declared_changes(root)
    return {p for p, _ in changes["git"] + changes["session"]}


def declared_notes(root: str, session: dict, changed: bool = True
                   ) -> list[str]:
    """`[TrueQuery]` lines about declarations: contracts, metrics or
    ignores.json that differ from git's HEAD or changed this session
    (with `changed`), and contract or metric files that don't load. Each
    is said once per session (and again when it changes)."""
    from truequery import declared as D
    said = session.setdefault("result_said", [])
    lines = []
    text = RP.changed_text(declared_changes(root)) if changed else None
    if text and f"changed\0{text}" not in said:
        said.append(f"changed\0{text}")
        lines.append(f"[TrueQuery] declarations and waivers changed "
                     f"({SA.shown(text)}): "
                     "tell the user, and confirm them with the owner before "
                     "relying on a result they decide.")
    for note in D.invalid_declarations(root):
        if f"invalid\0{note}" not in said:
            said.append(f"invalid\0{note}")
            lines.append(SA.shown(f"[TrueQuery] {note}. Tell the user."))
    return lines


def session_declared_changes(root: str) -> list[tuple[str, str]]:
    """[(path, "changed" | "added" | "removed")] for contracts/, metrics/
    and .truequery/ignores.json since the last agent session's first hook
    event, plus contract or metric files the hook saw edited (also in a
    nested contracts/ folder). Empty when no hook session recorded a
    baseline. Reads files and session.json only."""
    try:
        with PR.open_text(_session_path(root)) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    base = data.get("declared_base") if isinstance(data, dict) else None
    if not isinstance(base, dict):
        return []
    now = declared_state(root)
    out: dict[str, str] = {}
    for rel in set(base) | set(now):
        if base.get(rel) != now.get(rel):
            out[rel] = ("new" if rel not in base else
                        "deleted" if rel not in now else "changed")
    for key in ("declared_edits", "contracts_changed"):
        for rel in data.get(key) or []:
            if isinstance(rel, str) and rel not in out:
                out[rel] = "changed" if os.path.exists(
                    os.path.join(root, rel)) else "deleted"
    return sorted(out.items())


def result_check_summary(root: str, rels: list[str], config: dict | None
                         ) -> dict | None:
    """For the receipt: which of the SQL files `rels` (those touched this
    agent session or checked against the data; others are left out) had
    their current text checked against the data, by the hook or by
    `truequery verify --query`, and which didn't, with why. Reads
    session.json and the files only, never a database; holds file names,
    rule names and fixed reasons, never a value from the data. None when
    DATA.md declares no database (result checks can't run)."""
    if not isinstance(config, dict) or not config.get("connections"):
        return None
    from truequery.resultcheck import has_jinja
    session = load_session(root)
    entries = session.get("result_checks") or {}
    skipped = session.get("result_skipped") or {}
    touched = set(session.get("touched") or [])
    kinds = _query_kinds(config)
    checked, not_checked = [], []
    for rel in rels:
        if not is_sql_path(rel) or (rel not in touched and rel not in entries):
            continue
        text = _file_text(root, rel)
        sha = None if text is None else hashlib.sha256(
            text.encode("utf-8")).hexdigest()
        entry = entries.get(rel)
        if isinstance(entry, dict) and sha is not None \
                and entry.get("sql_sha256") == sha:
            open_ = [s for s in entry.get("open_findings") or []
                     if isinstance(s, str)]
            if entry.get("capped") and not open_:
                not_checked.append({
                    "file": rel, "action": True,
                    "reason": "a time or query limit, or a failed query, stopped some checks"})
                continue
            if entry.get("undecided") and not open_:
                # Re-running won't decide it: what the contract names
                # (against, keys) isn't there or can't be read.
                not_checked.append({
                    "file": rel, "action": False,
                    "reason": UNDECIDED_ADVICE})
                continue
            item = {
                "file": rel,
                "by": "hook" if entry.get("by") == "hook" else "verify",
                "open_findings": open_,
                "overridden": [s for s in entry.get("overridden") or []
                               if isinstance(s, str)],
                "cap_reached": bool(entry.get("cap_reached")),
                "capped": bool(entry.get("capped")),
                **({"declared_settled": [s for s in entry["declared_settled"]
                                         if isinstance(s, str)]}
                   if isinstance(entry.get("declared_settled"), list) else {}),
                **{k: [i for i in entry[k] if isinstance(i, dict)]
                   for k in ("requested", "excepted")
                   if isinstance(entry.get(k), list) and entry[k]}}
            if entry.get("undecided"):   # only then: the shape stays as it was
                item["undecided"] = True
            checked.append(item)
            continue
        skip = skipped.get(rel)
        action = True
        if text is not None and has_jinja(text):
            reason, action = ("a Jinja template: check the compiled SQL "
                              "(dbt compile)"), False
        elif text is not None and kinds and _not_runnable(text, kinds):
            reason, action = _not_runnable(text, kinds), False
        elif isinstance(skip, dict) and sha is not None \
                and skip.get("sql_sha256") == sha \
                and isinstance(skip.get("reason"), str):
            reason = f"the hook couldn't check it: {skip['reason']}"
        elif isinstance(entry, dict):
            reason = "changed since its last check"
        else:
            reason = "no check recorded yet"
        not_checked.append({"file": rel, "reason": reason, "action": action})
    inline = sum(1 for k in session.get("result_said") or []
                 if isinstance(k, str) and k.startswith("inline\0"))
    return {"checked": checked, "not_checked": not_checked,
            "inline_by_hook": inline,
            # Whether anything this session read the database (any file,
            # in scope or not, or an inline query).
            "database_read": bool(entries) or inline > 0}


def _query_kinds(config: dict) -> list[str]:
    """The kind of the default connection, else every declared kind."""
    connections = config.get("connections") or {}
    if not isinstance(connections, dict):
        return []
    name = config.get("default_connection")
    names = [name] if name in connections else list(connections)
    kinds = []
    for n in names:
        spec = connections.get(n)
        kind = spec.get("kind") if isinstance(spec, dict) else None
        if isinstance(kind, str) and kind not in kinds:
            kinds.append(kind)
    return kinds


def _not_runnable(sql: str, kinds: list[str]) -> str | None:
    """Why `verify --query` can't run this text on any of `kinds`, in the
    receipt's words, or None when it can (or when that can't be told)."""
    try:
        from truequery.adapters import sql_gate  # only for the receipt
        reasons = []
        for kind in kinds:
            gate = sql_gate.check_readonly(sql, kind)
            if gate.ok:
                return None
            reasons.append(str(gate.reason or ""))
    except Exception:  # noqa: BLE001 - unknown: don't claim it can't run
        return None
    first = reasons[0] if reasons else ""
    if "no query to run" in first:
        return "no query in it"
    if "statements found" in first:
        return "more than one statement: check each on its own"
    if "couldn't be parsed" in first:
        return "the query doesn't parse"
    return "not a read-only query"


def _file_text(root: str, rel: str) -> str | None:
    try:
        with PR.open_text(os.path.join(root, rel)) as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        return None


def session_contracts_changed(root: str) -> list[str]:
    """Contract/metric files the hook saw change during the last agent
    session (never later hand edits: nothing is re-compared here)."""
    try:
        with PR.open_text(_session_path(root)) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    return sorted({p for p in (data.get("contracts_changed") or [])
                   if isinstance(p, str)})


# Stamped in every session.json this version writes: a record without it
# was rewritten by an older TrueQuery (an MCP server or a `truequery` on
# PATH), which drops the fields it doesn't know (the baselines among them).
WRITER_KEY = "writer"


def save_session(root: str, session: dict) -> bool:
    """Atomic write (temp file + rename), plus a .gitignore so session
    state never lands in the user's repo. ignores.json stays committable.
    False when it couldn't be written (a link in the way)."""
    from truequery import __version__
    session.pop("_stop_clears", None)   # this event's only, never stored
    state_dir = os.path.join(root, ".truequery")
    try:
        # Never through a link (safewrite.UnsafePathError is an OSError):
        # skipped silently; dedup then degrades to "said again".
        safewrite.makedirs(root, state_dir)
        ignore = os.path.join(state_dir, ".gitignore")
        if not os.path.lexists(ignore):
            with safewrite.open_text(root, ignore, "x") as handle:
                handle.write("# TrueQuery session state (ignores.json is meant "
                             "to be committed)\nsession.json\nhook.log\n")
        safewrite.replace_text(root, _session_path(root), json.dumps(
            {"version": 2, WRITER_KEY: f"truequery {__version__}",
             **{name: session.get(name, _fresh_session()[name])
                for name in SESSION_FIELDS}},
            indent=2, sort_keys=True))
    except OSError:
        return False
    return True


def _key(finding) -> str:
    """rule + file + statement: stable across line shifts, and a new
    statement with the same rule in the same file is new."""
    return "\0".join((finding.rule, finding.file,
                      getattr(finding, "_stmt", None) or ""))


def _key_file(key: str) -> str:
    parts = key.split("\0")
    return parts[1] if len(parts) > 1 else ""


def _reported_keys(session: dict) -> dict[str, int]:
    return {entry["key"]: entry.get("line", 0)
            for entry in session.get("reported", [])
            if isinstance(entry, dict) and "key" in entry}


# -- messages -----------------------------------------------------------------
def _finding_line(finding) -> str:
    # One line, whatever the file's name or its SQL holds.
    return SA.shown(f"- {finding.file}:{finding.line} [{finding.rule}] "
                    f"{finding.why} (fix: {finding.fix})")


def triage_block(rel: str, new_findings: list) -> str:
    lines = [f"[TrueQuery] {plural(len(new_findings), 'new finding')} in "
             f"{SA.shown(rel)}"]
    for finding in new_findings[:MAX_FINDING_LINES]:
        lines.append(_finding_line(finding))
    first = new_findings[0]
    ignore = SA.command('truequery ignore add {rule} {target} --reason "..."',
                        {"target": "<file>:<line>"}, rule=first.rule,
                        target=f"{first.file}:{first.line}")
    lines.append(
        f"Triage: fix it; or ignore narrowly ({ignore} — line scope only); "
        "or ask once. File-level ignores need a human.")
    return "\n".join(lines)


def nudge_line(finding) -> str:
    return (f"[TrueQuery] still open: {finding.rule} "
            f"{SA.shown(finding.file)}:{finding.line} (seen)")


def clean_line(rel: str, modes=None) -> str:
    scoped = RP.judgment_in_scope(modes)
    lines = [f"[TrueQuery] checked {SA.shown(rel)} (file evidence): no new "
             "findings."]
    if scoped:
        lines.append(
            "That doesn't mean it's good — "
            f"{len(scoped)} judgment practices in scope "
            f"({', '.join(e['rule'] for e in scoped)}); "
            "run `truequery review` before merge.")
    return "\n".join(lines)


def unverified_block(diagnostics) -> str:
    reasons = []
    if any(E.parse_failed(d) for d in diagnostics):
        reasons.append("could not parse")
    if any(E.is_procedural(d) for d in diagnostics):
        reasons.append("procedural code")
    if any(d.message == E.TOO_LARGE for d in diagnostics):
        reasons.append("over the size limit")
    if any(d.message == E.NOT_A_FILE for d in diagnostics):
        reasons.append("not a regular file")
    why = " or ".join(reasons) + ", not checked"
    lines = [f"[TrueQuery] UNVERIFIED — {why}:"]
    for diagnostic in diagnostics[:5]:
        lines.append(SA.shown(f"- {diagnostic.file}: {diagnostic.message}"))
    if any(E.parse_failed(d) for d in diagnostics):
        lines.append("Run `truequery detect --verbose` for the full parse "
                     "error.")
    elif any(E.is_procedural(d) for d in diagnostics):
        lines.append("TrueQuery doesn't look inside procedural code yet; "
                     "review those statements yourself.")
    return "\n".join(lines)


def _git(root: str, *argv: str, timeout: float = 30) -> str | None:
    """stdout of a read-only, local git command; None on any failure.
    `core.fsmonitor` off: a folder's own `.git/config` can name a command
    there, which `git status` and `git ls-files` would run. The empty value
    turns it off in every git: git 2.36 and later read it as false, and
    older git reads an empty hook path as none."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        proc = subprocess.run(["git", "-c", "core.fsmonitor=", "-C", root,
                               *argv], capture_output=True,
                              text=True, timeout=timeout, env=env)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _in_git(root: str) -> bool:
    return (_git(root, "rev-parse", "--is-inside-work-tree") or "").strip() \
        == "true"


def _head_signatures(root: str, rel: str, dialect, mode,
                     fallback=None) -> set | None:
    """{(rule, stmt-hash)} for the file's git HEAD version, or None when
    there is no baseline (no git, untracked file, unreadable HEAD)."""
    if _git(root, "ls-files", "--error-unmatch", "--", rel) is None:
        return None  # untracked (or no git): no baseline
    head = _git(root, "show", f"HEAD:{rel}")
    if head is None:
        return None
    if rel.endswith(".py"):
        try:
            findings = E.check_python_file(head, rel, dialect, mode,
                                           fallback=fallback)[0]
        except Exception:
            return None
        return {(f.rule, getattr(f, "_stmt", None)) for f in findings}
    dialect = dialect or fallback
    try:
        res = analyzer.check_text(head, dialect=dialect, path=rel, mode=mode)
    except Exception:
        return None
    spans = E._chunk_hashes(head, dialect)
    return {(finding["rule"], E.stmt_hash_at(spans, finding["line"]))
            for finding in res["findings"]}


def attribute_findings(root: str, results, dialect, fallback=None) -> None:
    """Tag every finding against the git baseline: new (not in HEAD),
    existing (in HEAD), or attribution unknown (no baseline). HEAD
    content is read with `git show` — local and offline."""
    cache: dict[str, set | None] = {}
    in_git = _in_git(root)
    for result in results:
        if not in_git:
            cache[result.rel] = None
        elif result.rel not in cache:
            cache[result.rel] = _head_signatures(
                root, result.rel, dialect, result.mode, fallback)
        baseline = cache[result.rel]
        for finding in result.findings:
            if baseline is None:
                finding._attribution = "attribution unknown"
            elif (finding.rule,
                  getattr(finding, "_stmt", None)) in baseline:
                finding._attribution = "existing"
            else:
                finding._attribution = "new"


def stop_block(results, chain: int, fresh: list) -> str:
    """Stop speaks only for new, unacknowledged findings — one emission
    per finding, never a receipt (the receipt belongs to the skill's
    final message, e.g. `tq review`)."""
    files = len(results)
    head = (f"[TrueQuery] stop pass · {plural(files, 'file')} touched")
    if chain:
        head += f" · continuation {chain}/{MAX_CHAIN}"
    lines = [head]
    for finding in fresh[:MAX_FINDING_LINES]:
        tag = getattr(finding, "_attribution", "new")
        lines.append(_finding_line(finding) +
                     f" ({RP.ATTRIBUTION_WORDS.get(tag, tag)})")
    extra = len(fresh) - MAX_FINDING_LINES
    if extra > 0:
        lines.append(f"- ... and {extra} more (run `truequery review`)")
    return "\n".join(lines)


def envelope(harness: str, event: str, text: str, block: bool = True) -> dict:
    """PostToolUse: hookSpecificOutput.additionalContext on every harness
    (Codex documents it for PostToolUse too). Codex and Muse Stop take
    decision/block + reason; Claude Stop takes additionalContext, which
    its hooks docs define as non-error feedback that continues the turn."""
    name = "Stop" if event == "stop" else "PostToolUse"
    # A nudge (block=False) never blocks: on every harness it goes back
    # as context only.
    if harness in ("codex", "muse") and event == "stop" and block:
        return {"decision": "block", "reason": text}
    return {"hookSpecificOutput": {"hookEventName": name,
                                   "additionalContext": text}}


# -- passes -------------------------------------------------------------------
def immediate_pass(root: str, paths: list[str], session: dict,
                   dialect, settings=None, config=None) -> str | None:
    # Absolute paths: the hook's own cwd need not be the project root.
    results = run([os.path.join(root, p) for p in paths], root,
                  dialect=dialect, tiers={"immediate"}, settings=settings,
                  config=config)
    known = _reported_keys(session)
    texts = []
    diags = [d for r in results for d in r.diagnostics]
    if diags:
        texts.append(unverified_block(diags))
    for result in results:
        new = [f for f in result.findings
               if _key(f) not in known]
        old = [f for f in result.findings if _key(f) in known]
        if new:
            texts.append(triage_block(result.rel, new))
            for finding in result.findings:
                known[_key(finding)] = finding.line
            if result.rel in session.get("clean_acked", []):
                session["clean_acked"].remove(result.rel)
        elif old:
            for finding in old:
                texts.append(nudge_line(finding))
        elif result.verified and _had_reported(result.rel, session):
            if result.rel not in session.get("clean_acked", []):
                texts.append(clean_line(result.rel, [result.mode]))
                session["clean_acked"].append(result.rel)
    session["reported"] = [{"key": k, "line": line}
                           for k, line in sorted(known.items())]
    if not texts:
        return None
    return "\n".join(texts)


def _had_reported(rel: str, session: dict) -> bool:
    return any(_key_file(entry.get("key", "")) == rel
               for entry in session.get("reported", [])
               if isinstance(entry, dict))


def stop_pass(root: str, session: dict, dialect, continued: bool,
              settings=None, config=None) -> tuple[list | None, bool]:
    """(results, block_worthy). Block-worthy means findings the agent
    has not seen as baseline: new or attribution-unknown. All-existing
    findings stay silent so a clean stop really stops.

    Only the chain caused by our own feedback is bounded: a continued
    turn (stop_hook_active) may continue at most MAX_CHAIN times; a new
    turn always gets its Stop pass. Callers render per harness.
    """
    touched = [p for p in session.get("touched", [])
               if (is_sql_path(p) or p.lower().endswith(".py"))
               and os.path.isfile(os.path.join(root, p))]
    if not touched:
        return None, False  # nothing to pass over: silent
    if continued:
        session["chain"] = session.get("chain", 0) + 1
        if session["chain"] > MAX_CHAIN:
            return None, False  # chain cap: stay silent past it
    else:
        session["chain"] = 0
    results = run([os.path.join(root, p) for p in touched], root,
                  dialect=dialect, settings=settings, config=config)
    # COUNT(*) over an outer join that only a declared key kept quiet: the
    # end of turn warns (`declared_clear_note`), not this pass's findings.
    session["_stop_clears"] = [
        c for r in results for c in getattr(r, "declared_clears", []) or []
        if c.get("rule") == COUNT_STAR_RULE]
    attribute_findings(root, results, dialect, P.connection_dialect(config))
    known = _reported_keys(session)
    for result in results:
        for finding in result.findings:
            known[_key(finding)] = finding.line
    session["reported"] = [{"key": k, "line": line}
                           for k, line in sorted(known.items())]
    block = any(getattr(f, "_attribution", "") in ("new",
                                                   "attribution unknown")
                for r in results for f in r.findings)
    # A touched file that did not parse is never a silent pass.
    block = block or any(not r.verified for r in results)
    return results, block


COUNT_STAR_RULE = "sql/count-star-after-left-join"


def declared_clear_note(root: str, session: dict) -> str | None:
    """Until W3-4b (owner, 2026-12-29): a `[TrueQuery]` warning for each
    file whose `COUNT(*)` over an outer join only a declared key (a
    contract, a dbt test) keeps quiet, from this Stop's static pass. Said
    once per file text; never blocking; nothing when no declared key
    cleared a finding."""
    clears = session.pop("_stop_clears", None) or []
    said = session.setdefault("result_said", [])
    lines = []
    for c in clears:
        [item] = RP.clear_items([c])
        key = f"declared_clear\0{item}\0{_file_sha(root, c.get('file') or '')}"
        if key in said:
            continue
        said.append(key)
        lines.extend(f"[TrueQuery] warning: {w}"
                     for w in RP.declared_clear_warnings([c]))
    return "\n".join(lines) or None


def _settings_baseline(session, fp: str) -> str | None:
    """Compare this event's rule-settings fingerprint with the session's.

    Returns "changed" when a human changed a rule setting under the same
    engine version; a one-line update note when the engine version changed
    (a new version brings a different set of rules, so its fingerprint
    differs although nobody changed a setting: no confirm request then,
    even if a setting changed in the same moment); None otherwise. An old
    session.json with no stored version gets a fresh baseline, silently.
    The new fingerprint and version always become the baseline."""
    from truequery import __version__
    prev_fp = session.get("config_fp")
    prev_version = session.get("config_version")
    session["config_fp"] = fp
    session["config_version"] = __version__
    if prev_fp is None or prev_version is None:
        return None
    if prev_version != __version__:
        return (f"[TrueQuery] TrueQuery was updated this session "
                f"({SA.shown(prev_version)} → {__version__}).")
    return "changed" if prev_fp != fp else None


def _version_notice(session) -> str | None:
    """Once per session: the plugin's shim says which engine version it
    expects (TRUEQUERY_PLUGIN_VERSION). If this engine is another one, it
    still checks, but says how to get the matching engine."""
    from truequery import __version__
    wanted = os.environ.get("TRUEQUERY_PLUGIN_VERSION", "").strip()
    # A version goes into the command below: never anything else.
    if (not wanted or wanted == __version__
            or not re.fullmatch(r"[0-9][0-9A-Za-z.+!]{0,39}", wanted)):
        return None
    key = f"{__version__}->{wanted}"
    if session.get("version_noted") == key:
        return None
    session["version_noted"] = key
    return (f"[TrueQuery] The checker is {__version__} but the plugin is "
            f"{wanted}. Results may be out of date; tell the user to install "
            f'uv (https://docs.astral.sh/uv/) so the plugin runs its own '
            f'checker, or to run: pip install -U truequery=={wanted}')


def _stop_text(root, session, dialect, continued, settings,
               config, harness="claude") -> str | None:
    """Stop speaks only for findings that are new (or unattributable) and
    not yet said this session; a clean or already-reported pass is
    silent, so the turn really ends."""
    # Where per-edit output reaches the model (Claude Code, and Muse: its
    # PostToolUse output lands in the turn as context, seen in live runs),
    # findings said after an edit are said once: the end-of-turn pass
    # doesn't repeat them. Codex relies on the Stop block, so it still
    # carries every new finding there.
    said = (set(_reported_keys(session))
            if harness in ("claude", "muse") else set())
    results, block = stop_pass(root, session, dialect, continued,
                               settings=settings, config=config)
    if not block:
        return None
    seen = _blocked_sigs(session)
    fresh = [f for r in results for f in r.findings
             if getattr(f, "_attribution", "") in ("new", "attribution unknown")
             and tuple(_sig(f)) not in seen and _key(f) not in said]
    diags = [d for r in results for d in r.diagnostics
             if ("unverified", f"{d.file}\0{d.message}") not in seen]
    if not fresh and not diags:
        return None
    for finding in fresh:
        session["blocked"].append(_sig(finding))
    for diag in diags:
        session["blocked"].append(["unverified", f"{diag.file}\0{diag.message}"])
    texts = [stop_block(results, session.get("chain", 0), fresh)] if fresh else []
    if diags:
        texts.append(unverified_block(diags))
    return "\n".join(texts)


def _file_sha(root: str, rel: str) -> str | None:
    import hashlib
    try:
        with PR.open_text(os.path.join(root, rel)) as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


UNDECIDED_ADVICE = (
    "a comparison declared in reconciles_with was not decided: check that its "
    "against and keys in the contract name a table or file and columns that "
    "exist, and if they look wrong ask the owner to fix them; running the "
    "query again will not decide it")


def _stopped_skip(session: dict, root: str, rel: str) -> str | None:
    """The hook's skip reason for this text of `rel` when a limit or an
    undecided declared comparison stopped its checks (None otherwise)."""
    from truequery import hookquery as HQ
    skip = (session.get("result_skipped") or {}).get(rel)
    if not isinstance(skip, dict) or skip.get("sql_sha256") != _file_sha(
            root, rel):
        return None
    reason = skip.get("reason")
    return reason if reason in {HQ.SKIP_WORDS[r] for r in HQ._STOPPED} \
        else None


def result_stop_text(root: str, session: dict, config: dict | None,
                     found: dict | None = None) -> tuple[str | None, bool]:
    """(text, block) for the result-check loop, from session.json. This
    function itself never touches a database; with `hook_result_checks` on,
    the hook first runs the checks (hookquery.stop_checks) and passes the
    finding lines it got as `found` ({rel: lines}), shown above that file's
    block. With the setting off (or a default connection the hook can't
    read), `found` is None and nothing reads a database at Stop. Each
    message is said once:
    - open result findings, cap not reached: block;
    - the file changed since its last `verify --query`: nudge;
    - a connection is declared and the file never ran: nudge;
    - an override hid a finding: a note (an override is never a pass);
    - cap reached: silent, unless the hook's own check at this Stop found
      something: then its lines and the cap message, without blocking."""
    from truequery.resultcheck import RETRY_CAP, shown_attempt
    entries = session.get("result_checks") or {}
    has_connection = bool((config or {}).get("connections"))
    said = session.setdefault("result_said", [])
    blocks, nudges = [], []

    def once(key: str) -> bool:
        if key in said:
            return False
        said.append(key)
        return True

    for rel in session.get("touched", []):
        if not is_sql_path(rel) or not os.path.isfile(os.path.join(root, rel)):
            continue
        # The name as shown (one line), and the command that checks it.
        name = SA.shown(rel)
        verify = SA.command("truequery verify --query {file}", file=rel)
        entry = entries.get(rel)
        if not isinstance(entry, dict):
            stopped = _stopped_skip(session, root, rel) if has_connection \
                else None
            if stopped and once(f"stopped\0{rel}\0{_file_sha(root, rel)}"):
                from truequery import hookquery as HQ
                if stopped == HQ.SKIP_WORDS["a declared reconcile undecided"]:
                    nudges.append(
                        f"[TrueQuery] {name} ran against the data, but "
                        f"{UNDECIDED_ADVICE}. {verify} "
                        "shows which comparison and why; tell the user.")
                elif stopped == HQ.SKIP_WORDS["a measured key not re-confirmed"]:
                    nudges.append(
                        f"[TrueQuery] {name} ran against the data, but the "
                        "double-counting check needed a key measured by "
                        "`truequery init --from-db --measure` that doesn't hold "
                        "now, or couldn't be checked again, so it didn't run: "
                        f"{verify} shows which key and "
                        "why; tell the user (a key whose values repeat now "
                        "can't be used; if the check couldn't run, measure "
                        "again).")
                else:
                    nudges.append(
                        f"[TrueQuery] {name} ran against the data, but a time "
                        "or query limit, or a failed query, stopped some of "
                        f"its checks: run {verify} to see which, and tell "
                        "the user what was not checked.")
                continue
            if has_connection and once(f"norun\0{rel}"):
                nudges.append(
                    f"[TrueQuery] {name} wasn't run against the data this "
                    f"session: run {verify} before giving any number from "
                    "it.")
            continue
        sha = _file_sha(root, rel)
        if sha is not None and sha != entry.get("sql_sha256"):
            if once(f"stale\0{rel}\0{sha}"):
                last = ("TrueQuery last checked it against the data"
                        if entry.get("by") == "hook" else
                        "its last `truequery verify --query`")
                nudges.append(
                    f"[TrueQuery] {name} changed since {last}: run "
                    f"{verify}.")
            continue
        if entry.get("cap_reached"):
            lines = (found or {}).get(rel)
            if lines and once(f"cap\0{rel}\0{sha}"):
                nudges.extend(lines)
            continue
        open_ = [s for s in entry.get("open_findings") or []
                 if isinstance(s, str)]
        attempt = shown_attempt(entry.get("attempts"))
        if open_ and once(f"block\0{rel}\0{sha}"):
            blocks.extend((found or {}).get(rel, []))
            if found is not None:  # the hook re-checks it at the end
                todo = (f"fix the query (TrueQuery re-checks it at the end "
                        f"of the turn; run {verify} to see the rows)")
            else:
                todo = f"fix and re-run {verify}"
            blocks.append(
                f"[TrueQuery] open result finding on {name} (attempt "
                f"{attempt}/{RETRY_CAP}): {', '.join(open_)} — {todo}, or "
                "ask the user if it is intended (row duplication, no rows, "
                "an empty column).")
            asked = [f"{r.get('rule')} ({r.get('declaration')})"
                     for r in entry.get("requested") or []
                     if isinstance(r, dict)]
            if asked:
                blocks.append(SA.shown(
                    f"[TrueQuery] waiver requested with truequery ignore "
                    f"add, not approved by the owner: {', '.join(asked)} on "
                    f"{rel} stays open. Tell the user; only the owner can "
                    "waive it, with an "
                    "exception (reason, expires) in the contract or metric "
                    "file."))
        hidden = [s for s in entry.get("overridden") or [] if isinstance(s, str)]
        if hidden and once(f"override\0{rel}\0{sha}"):
            nudges.append(SA.shown(
                f"[TrueQuery] {', '.join(hidden)} on {rel} is ignored by an "
                "override, not fixed: say so in the receipt."))
    texts = blocks + nudges
    return ("\n".join(texts) if texts else None), bool(blocks)


def _sig(finding) -> list:
    return [finding.rule, getattr(finding, "_stmt", None)]


def _blocked_sigs(session: dict) -> set[tuple]:
    return {tuple(e) for e in session.get("blocked", [])
            if isinstance(e, list) and len(e) == 2}


# -- install --------------------------------------------------------------------
# Per harness: config files (the one `install` writes first), the
# PostToolUse matcher for its edit tools, and the trust step the user
# still has to take. Claude's project hooks go to settings.local.json:
# the hook command is an absolute path on this machine, so it must not
# land in the shared, committed settings.json.
HARNESSES = {
    "claude": ((os.path.join(".claude", "settings.local.json"),
                os.path.join(".claude", "settings.json")),
               "^Edit$|^Write$|^MultiEdit$|^NotebookEdit$|^Bash$",
               "accept the workspace trust dialog for hooks to run"),
    "codex": ((os.path.join(".codex", "hooks.json"),),
              "Write|Edit",  # the Codex hooks docs' file-edit example
              "approve the hook once via /hooks (trust is hash-recorded)"),
    "muse": ((os.path.join(".muse", "hooks.json"),),
             "edit_file|write_file|multi_edit|apply_patch|bash",
             "trust this workspace for hooks to run (first-run dialog, "
             "or muse exec --trust-workspace)"),
}


class ConfigShapeError(ValueError):
    pass


# `tq hook`, `/x/truequery hook`, `"C:\\Program Files\\truequery.exe" hook`.
_OURS = re.compile(r"""(?:^|[\s"'/\\])(?:tq|truequery)(?:\.exe)?["']?\s+hook\b""",
                   re.IGNORECASE)


def _is_ours(command) -> bool:
    """A hook command `tq install` wrote (not the plugin's shim)."""
    return isinstance(command, str) and bool(_OURS.search(command))


def _scope_root(args) -> str:
    return (os.path.expanduser("~") if args.scope == "global"
            else os.path.abspath("."))


def _targets(args, default_all: bool) -> list[str]:
    if args.harness != "auto":
        return [args.harness]
    return list(HARNESSES) if default_all else ["claude"]


def _config_files(name: str, args) -> list[str]:
    files = HARNESSES[name][0]
    if name == "claude" and args.scope == "global":
        files = (os.path.join(".claude", "settings.json"),)
    return [os.path.join(_scope_root(args), rel) for rel in files]


def _read_config(path: str) -> dict:
    """Decoded config ({} when absent). Raises ConfigShapeError when the
    file is not a JSON object with a well-formed hooks block: we never
    rewrite a config we can't parse."""
    try:
        with PR.open_text(path) as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigShapeError(f"{path} is not valid JSON ({exc})") from None
    if not isinstance(data, dict):
        raise ConfigShapeError(f"{path} is not a JSON object")
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict) or not all(
            isinstance(groups, list) for groups in hooks.values()):
        raise ConfigShapeError(f"{path}: \"hooks\" must map each event to "
                               "a list of hook groups")
    return data


def _write_config(path: str, data: dict, root: str | None = None) -> None:
    """`root` given (project scope): never through a link under it
    (raises safewrite.UnsafePathError). Global scope writes the user's own
    home config, which may well be a link they made (dotfiles)."""
    text = json.dumps(data, indent=2) + "\n"
    if root is not None:
        safewrite.makedirs(root, os.path.dirname(path) or root)
        safewrite.replace_text(root, path, text)
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


def _guard_root(args) -> str | None:
    return None if args.scope == "global" else _scope_root(args)


def _our_commands(config: dict) -> list[str]:
    return [h["command"] for groups in config.get("hooks", {}).values()
            for g in groups if isinstance(g, dict)
            for h in g.get("hooks", []) if isinstance(h, dict)
            and _is_ours(h.get("command"))]


def _with_our_hooks(config: dict, matcher: str, command: str
                    ) -> tuple[dict, list[str], bool]:
    """(config, replaced, changed): config with one PostToolUse and one
    Stop entry of ours running `command`. An entry of ours with another
    command (a path that's gone, an older install) gets this command, its
    other keys kept; its old command is listed in `replaced`. A second
    entry of ours in the same event is removed. Other tools' entries are
    never touched. `changed` is False when the file would be the same."""
    hooks = config.setdefault("hooks", {})
    entry = {"type": "command", "command": command,
             "timeout": TIMEOUT_SECONDS}
    replaced: list[str] = []
    changed = False
    for event, group in (("PostToolUse", {"matcher": matcher}),
                         ("Stop", {})):
        kept_one, groups = False, []
        for g in hooks.get(event, []):
            if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
                groups.append(g)
                continue
            entries = []
            for h in g["hooks"]:
                if isinstance(h, dict) and _is_ours(h.get("command")):
                    if kept_one:
                        changed = True  # a second entry of ours
                        continue
                    kept_one = True
                    if h["command"] != command:
                        if h["command"] not in replaced:
                            replaced.append(h["command"])
                        h = {**h, "command": command}
                        changed = True
                entries.append(h)
            if entries or not g["hooks"]:
                groups.append({**g, "hooks": entries})
        if not kept_one:
            groups.append({**group, "hooks": [dict(entry)]})
            changed = True
        hooks[event] = groups
    return config, replaced, changed


def _program(command: str) -> str | None:
    """The program a hook command starts: its first word, or the quoted
    path at its start."""
    command = command.strip()
    if command.startswith('"'):
        end = command.find('"', 1)
        return command[1:end] if end > 0 else None
    return command.split()[0] if command else None


def _missing_programs(name: str, args) -> list[str]:
    """Programs named by a full path in entries of ours that don't exist
    (a uv cache that was cleared, a removed install). A bare name (`uvx`,
    `truequery`) is looked up on PATH when the hook runs: not judged."""
    out = []
    for path in _config_files(name, args):
        try:
            commands = _our_commands(_read_config(path))
        except ConfigShapeError:
            continue
        for command in commands:
            program = _program(command)
            if (program and os.path.isabs(program)
                    and not os.path.exists(program) and program not in out):
                out.append(program)
    return out


def _plugin_enabled(args) -> str | None:
    """Path of a Claude settings file that enables the truequery plugin."""
    candidates = [os.path.join(os.path.expanduser("~"), ".claude",
                               "settings.json")]
    if args.scope != "global":
        candidates += _config_files("claude", args)
    for path in candidates:
        try:
            config = _read_config(path)
        except ConfigShapeError:
            continue
        enabled = config.get("enabledPlugins")
        if isinstance(enabled, dict) and any(
                key.split("@")[0] == "truequery" and value is True
                for key, value in enabled.items()):
            return path
    return None


def install(args) -> int:
    """Write hook configs for one harness (Claude Code unless --harness
    says otherwise). Idempotent and merge-aware: other tools' hooks and
    settings are kept. A config we can't parse is left untouched."""
    targets = _targets(args, default_all=False)
    if "claude" in targets and _plugin_enabled(args):
        print("truequery install: the truequery plugin is enabled, and its hooks "
              "are already active; not installing a second copy")
        targets.remove("claude")
    if targets and _plugin_launcher():
        print(_plugin_launcher_text(args), file=sys.stderr)
        return 2
    for name in targets:
        found = _config_to_change(name, args)
        if isinstance(found, ConfigShapeError):
            print(f"truequery install: {found}. Nothing was changed; fix the "
                  "file and run install again.", file=sys.stderr)
            return 2
        path, config = found
        command = _hook_command(name)
        config, replaced, changed = _with_our_hooks(
            config, HARNESSES[name][1], command)
        if not changed:
            print(f"truequery install: already installed in {SA.shown(path)} "
                  f"(hook command {SA.shown(command)}); nothing changed")
            continue
        try:
            _write_config(path, config, _guard_root(args))
        except safewrite.UnsafePathError as exc:
            print(f"truequery install: not written: {exc}. Nothing was "
                  "changed.", file=sys.stderr)
            return 2
        for old in replaced:
            print(f"truequery install: replaced {SA.shown(old)} with "
                  f"{SA.shown(command)}")
        print(f"truequery install: wrote {path}")
        print(f"truequery install: hook command is {command}")
        print(f"truequery install: {HARNESSES[name][2]}")
    return 0


def _config_to_change(name: str, args):
    """(path, config) of the file to write: the first of the harness's
    files that already holds an entry of ours, else its first file. A
    ConfigShapeError when the file to write can't be read."""
    files = _config_files(name, args)
    first = None
    for path in files:
        try:
            config = _read_config(path)
        except ConfigShapeError as exc:
            if path == files[0]:
                first = exc
            continue
        if _our_commands(config):
            return path, config
        if path == files[0]:
            first = (path, config)
    return first


def scan(args) -> dict:
    """{harness: (state, detail)}. state is `off`, `tq-install` (hooks
    written by `tq install`) or `plugin` (the truequery plugin is
    enabled in Claude Code and its own hooks are active)."""
    out = {}
    for name in _targets(args, default_all=True):
        if name == "claude":
            plugin = _plugin_enabled(args)
            if plugin:
                out[name] = ("plugin", f"plugin enabled ({plugin})")
                continue
        found = None
        for path in _config_files(name, args):
            try:
                if _our_commands(_read_config(path)):
                    found = path
                    break
            except ConfigShapeError:
                continue
        out[name] = (("tq-install", f"hooks written by truequery install ({found})") if found
                     else ("off", "no truequery hooks"))
    return out


def status(args) -> int:
    """Report hook state per harness. Never writes."""
    found_plugin = False
    for name, (state, detail) in scan(args).items():
        print(f"truequery status: {name}: {state} — {detail}")
        found_plugin = found_plugin or state == "plugin"
        if state == "tq-install":
            again = SA.command("truequery install --harness {h}", h=name)
            for program in _missing_programs(name, args):
                print(f"truequery status: {name}: its hook command runs "
                      f"{SA.shown(program)}, which doesn't exist, so the hook "
                      f"doesn't run: run {again} again")
    if found_plugin:
        print("truequery status: plugin hooks are active; do not also run "
              "`truequery install` (never double-install)")
    return 0


def _without_our_hooks(config: dict) -> int:
    """Remove tq-installed hook entries in place; drop groups and events
    left empty. Returns the number of entries removed. Other tools'
    entries are untouched."""
    removed = 0
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    for event in list(hooks):
        kept_groups = []
        for group in hooks[event]:
            if not isinstance(group, dict) or not isinstance(
                    group.get("hooks"), list):
                kept_groups.append(group)
                continue
            kept = [h for h in group["hooks"]
                    if not (isinstance(h, dict) and _is_ours(h.get("command")))]
            removed += len(group["hooks"]) - len(kept)
            if kept:
                kept_groups.append({**group, "hooks": kept})
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    if not hooks:
        del config["hooks"]
    return removed


def uninstall(args) -> int:
    """Remove tq-installed hook entries from every harness config. The
    plugin's own hooks belong to the plugin manager: disable the plugin
    there instead."""
    removed = 0
    for name in _targets(args, default_all=True):
        for path in _config_files(name, args):
            try:
                config = _read_config(path)
            except ConfigShapeError as exc:
                print(f"truequery uninstall: skipped {exc}", file=sys.stderr)
                continue
            count = _without_our_hooks(config) if config else 0
            if count:
                try:
                    _write_config(path, config, _guard_root(args))
                except safewrite.UnsafePathError as exc:
                    print(f"truequery uninstall: skipped {path}: {exc}",
                          file=sys.stderr)
                    continue
                removed += count
    if _plugin_enabled(args):
        print("truequery uninstall: the truequery plugin is enabled; its hooks are "
              "left alone (disable the plugin to turn them off)")
    print(f"truequery uninstall: removed {removed} hook entr"
          f"{'y' if removed == 1 else 'ies'} written by truequery install")
    return 0


# -- entry ----------------------------------------------------------------------
@analyzer.quiet_sqlglot()
def main(args) -> int:
    started = time.monotonic()
    harness = args.harness
    event = getattr(args, "event", "auto")
    raw = read_stdin()
    if not raw.strip():
        return 0  # missing launcher/input = silent no-op
    try:
        payload = json.loads(raw)
    except ValueError:
        return 0
    if not isinstance(payload, dict):
        return 0
    if harness == "auto":
        harness = detect_harness(payload)
    if harness not in ("claude", "codex", "muse"):
        return 0  # only Claude Code, Codex and Muse are supported
    if event == "auto":
        event = detect_event(payload)
    claimed = payload.get("cwd")
    root = (claimed if isinstance(claimed, str)
            and os.path.isdir(claimed) else os.path.abspath("."))
    paths = []
    contract_edits = []
    ignores_edits = []
    config_edit = False
    if event == "post":
        raw_paths = extract_paths(payload)
        config_edit = any(is_user_config_path(p, root) for p in
                          raw_paths + _shell_write_targets(payload))
        real_root = os.path.realpath(root)
        for p in raw_paths:
            full = os.path.realpath(p if os.path.isabs(p)
                                    else os.path.join(root, p))
            if os.path.isfile(full) and P.is_contract_or_metric_path(full, root):
                contract_edits.append(
                    os.path.relpath(full, real_root).replace(os.sep, "/"))
            elif os.path.relpath(full, real_root).replace(
                    os.sep, "/") == IGNORES_REL:
                ignores_edits.append(IGNORES_REL)
        paths = [p for p in raw_paths
                 if is_sql_path(p) or p.lower().endswith(".py")]
        paths = [p for p in paths
                 if (os.path.isfile(os.path.join(root, p))
                     or os.path.isfile(p))
                 and is_checked_path(p, root)]
        if not paths and not contract_edits and not ignores_edits \
                and not config_edit and not _may_run_sql(payload, root):
            # No SQL or contract/metric in the edited files (or no files at
            # all: a reminder, a skill load), and no SQL run through the shell
            # with hook_result_checks on: a silent no-op that never loads or
            # saves the session.
            return 0
    # A continued turn extends the chain (bounded); a new turn resets it.
    continued = payload.get("stop_hook_active") is True
    session = load_session(root, session_key(harness, payload))
    # The record was taken this session (the marker says so) and is gone:
    # never take it again in silence (it would hide what changed). One an
    # older TrueQuery rewrote is said once, then taken again.
    try:
        lost = baselines_lost(root, session)
    except Exception:  # noqa: BLE001 - never break the session
        lost = None
    need_marker = False
    if lost != "missing":
        fresh = _record_missing(session)
        try:
            record_declared_baseline(root, session,
                                     contract_edits + ignores_edits)
        except Exception:  # noqa: BLE001 - never break the session
            pass
        try:
            record_user_config_baseline(session, config_edit)
        except Exception:  # noqa: BLE001 - never break the session
            pass
        try:
            need_marker = fresh and lost is None or read_marker(root) is None
        except Exception:  # noqa: BLE001 - never break the session
            need_marker = False
    if lost:
        # Said at this event; at SessionStart (which prints nothing) kept
        # for the next one. Once per session (result_said).
        pending = session.setdefault("pending_notes", [])
        if f"record_{lost}" not in pending:
            pending.append(f"record_{lost}")
    if event == "session_start":
        # Only the baselines, before the agent can change anything; says
        # nothing (what SessionStart prints goes into the agent's context).
        if save_session(root, session) and need_marker:
            _write_marker_quietly(root, session)
        return 0
    notice = None
    updated = None  # rule-settings baseline result, see _settings_baseline
    block = False  # only result-check nudges alone stay non-blocking
    text = None
    try:
        # A broken DATA.md or user config must not silently disable
        # checking: say so once per distinct problem, then run on what
        # still loads (shipped defaults for the broken layer).
        problem = None
        try:
            cfg = P.load_config(root)
        except P.ConfigError as exc:
            cfg, problem = None, exc
        try:
            eff = S.effective(project=cfg or {})
        except P.ConfigError as exc:
            eff, problem = S.effective(project=cfg or {}, user={}), problem or exc
        if problem is None:
            session.pop("config_error", None)
        elif session.get("config_error") != str(problem):
            session["config_error"] = str(problem)
            notice = (f"[TrueQuery] {problem}. Checks ran on shipped "
                      "defaults until it is fixed.")
        dialect = (cfg or {}).get("dialect")  # the engine adds the
        # declared database's kind itself (P.connection_dialect)
        fp = eff.fingerprint()
        updated = _settings_baseline(session, fp)
        if updated == "changed":
            notice = S.NOTICE
        # Watch the folders the checks read for the files this session
        # touches. Say a change once, when the content changes; the first
        # event of a session has nothing to compare, so an edit then counts.
        # A folder once watched stays watched, so a file never looks deleted
        # just because this event touched other files. The root contracts/
        # and metrics/ count as watched before they exist, so a first
        # contract written there (by an edit or a shell command) is a change.
        here = [P._rel(p if os.path.isabs(p) else os.path.join(root, p),
                       root) for p in paths]
        prev_watch = set(session.get("contracts_watch") or [])
        watch = sorted(prev_watch | set(P.contract_dirs(
            root, list(session.get("touched") or []) + here + contract_edits)))
        cur_cfp = P.contracts_fingerprint(root, watch)
        prev_cfp = session.get("contracts_fp")
        known = prev_watch | {"contracts", "metrics"}
        if isinstance(prev_cfp, dict):
            newly_changed = [
                rel for rel in sorted(set(prev_cfp) | set(cur_cfp))
                if prev_cfp.get(rel) != cur_cfp.get(rel)
                and (rel in prev_cfp or rel in contract_edits
                     or os.path.dirname(rel) in known)]
        else:
            newly_changed = sorted(set(contract_edits))
        session["contracts_fp"] = cur_cfp
        session["contracts_watch"] = watch
        if newly_changed:
            recorded = session.setdefault("contracts_changed", [])
            for rel in newly_changed:
                if rel not in recorded:
                    recorded.append(rel)
            c_msg = (f"[TrueQuery] contracts/metrics changed this session "
                     f"({', '.join(map(SA.shown, newly_changed))}) — confirm contract or "
                     f"metric edits with the user; never alter contracts or "
                     f"metrics to silence a finding.")
            notice = c_msg if notice is None else notice + "\n" + c_msg
        hook_settings = eff.check_map()
        if event == "stop":
            text = _stop_text(root, session, dialect, continued,
                              hook_settings, cfg or {}, harness)
            block = text is not None
            found = None
            if eff.hook_result_checks and cfg:
                from truequery import hookquery  # only with the setting on
                found = hookquery.stop_checks(root, cfg, session, continued)
            r_text, r_block = result_stop_text(root, session, cfg, found)
            if r_text:
                block = r_block or text is not None
                text = r_text if text is None else text + "\n" + r_text
            # A warning, never a block (until W3-4b checks it on the data).
            c_text = declared_clear_note(root, session)
            if c_text:
                text = c_text if text is None else text + "\n" + c_text
            # After data work, the end of the turn names changed or broken
            # declarations, so the agent tells the user (a nudge).
            if (session.get("touched") or session.get("result_checks")
                    or session_declared_changes(root)):
                d_lines = declared_notes(root, session)
                if d_lines:
                    d_text = "\n".join(d_lines)
                    text = d_text if text is None else text + "\n" + d_text
            # A change to the user's own config (where allow_write_role,
            # mysql_functions and rule settings live) is always named, and
            # so is a record that went missing.
            u_text = (None if lost == "missing"
                      else user_config_note(session,
                                            user_config_change(session)))
            if u_text:
                text = u_text if text is None else text + "\n" + u_text
        elif paths:
            rels = [P._rel(p if os.path.isabs(p) else os.path.join(root, p),
                           root) for p in paths]
            for rel in rels:
                if rel not in session.get("touched", []):
                    session.setdefault("touched", []).append(rel)
            if eff.interrupt_edits:
                text = immediate_pass(root, rels, session, dialect,
                                      settings=hook_settings, config=cfg or {})
        if event != "stop" and eff.hook_result_checks and cfg:
            shell = _shell_command(payload)
            if shell is not None:
                from truequery import hookquery  # only with the setting on
                q_text = hookquery.post_tool_use(root, cfg, session, *shell)
                if q_text:
                    text = q_text if text is None else text + "\n" + q_text
        for key in session.pop("pending_notes", None) or []:
            r_note = record_missing_note(session, key.split("_", 1)[1])
            if r_note:
                text = r_note if text is None else text + "\n" + r_note
        session["pending_notes"] = []
        mismatch = _version_notice(session)
        if mismatch:
            notice = mismatch if notice is None else mismatch + "\n" + notice
        if notice is not None:
            text = notice if text is None else notice + "\n" + text
        if updated not in (None, "changed"):
            # Said once, never blocking: an update is not a settings change.
            text = updated if text is None else updated + "\n" + text
    except Exception:
        return 0  # never break the session
    finally:
        if save_session(root, session) and need_marker:
            _write_marker_quietly(root, session)
    if args.log_file:
        try:
            with open(args.log_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    {"harness": harness, "event": event,
                     "elapsed_ms": int((time.monotonic() - started) * 1000),
                     "output": bool(text)}) + "\n")
        except OSError:
            pass
    if not text:
        return 0
    block = block or notice is not None
    print(json.dumps(envelope(harness, event, text, block)))
    return 0
