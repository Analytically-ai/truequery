#!/bin/sh
# TrueQuery plugin hook shim. It runs the checker that ships with this
# plugin, so a plugin update can never leave an old checker behind:
#   1. this plugin's own engine via uv, installed editable: it always runs
#      the code in this plugin folder, never a stale cached build;
#   2. if uv is there but can't start it (no Python 3.11 or newer, or the
#      first run can't reach the package index), one line saying so and
#      why, once per session: never another `truequery`, which may be old;
#   3. with no uv at all, whatever `truequery` is on PATH, told which
#      version the plugin expects (it then asks the user to upgrade, once
#      per session);
#   4. else one line saying why nothing was checked.
# Hooks run with the user's project as the working folder. uv's settings
# and the Python come from outside it: the settings are looked up from the
# plugin folder, as uvx does (the user's own uv config still applies), and
# the Python is found from the plugin folder, without the project's own
# folders or an activated environment's, and passed by its full path.
# It never breaks a session: it always exits 0. It calls `truequery`, never
# the short `tq` alias, which other tools also use. The plugin root comes
# from CLAUDE_PLUGIN_ROOT (Muse also sets MUSE_PLUGIN_ROOT), else this
# script's own location.
ROOT="${CLAUDE_PLUGIN_ROOT:-${MUSE_PLUGIN_ROOT:-$(CDPATH= cd -- "$(dirname -- "$0")/.." 2>/dev/null && pwd)}}"
WANT=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
  "$ROOT/.claude-plugin/plugin.json" 2>/dev/null | head -n 1)
TRUEQUERY_PLUGIN_VERSION="$WANT"
export TRUEQUERY_PLUGIN_VERSION
# PYTHONPATH and PYTHONHOME are the user's settings for their own Python
# work; the engine needs neither, and an empty or relative PYTHONPATH entry
# means the current folder, the project.
unset PYTHONPATH PYTHONHOME
# Bytecode goes to the user's own cache, never into the plugin folder.
# Some agents run hooks with a cleared environment and no HOME: then no
# bytecode is written at all, never a fixed folder in a shared place.
# (A relative XDG_CACHE_HOME or HOME is ignored, as the XDG spec says.)
CACHE_HOME=$XDG_CACHE_HOME
case "$CACHE_HOME" in /*) ;; *) CACHE_HOME=${HOME:+$HOME/.cache} ;; esac
case "$CACHE_HOME" in /*) ;; *) CACHE_HOME= ;; esac
if [ -n "$CACHE_HOME" ]; then
  PYTHONPYCACHEPREFIX="$CACHE_HOME/truequery/pycache"
  export PYTHONPYCACHEPREFIX
else
  unset PYTHONPYCACHEPREFIX
  PYTHONDONTWRITEBYTECODE=1
  export PYTHONDONTWRITEBYTECODE
fi

# Read the hook event once, so a failed attempt can't swallow it.
PAYLOAD=$(cat)

# The event's own folder: the first "cwd" at the top, read only from the
# part before "tool_input" and "tool_response" (what a tool was given or
# printed may hold a "cwd" of its own), and only an absolute path without
# an escape. Sets CWD, or leaves it empty when it can't be read.
payload_cwd() {
  CWD=${PAYLOAD%%\"tool_input\"*}
  CWD=${CWD%%\"tool_response\"*}
  CWD=$(printf '%s' "$CWD" | grep -oE \
    '"cwd"[[:space:]]*:[[:space:]]*"[^"]*"' | head -n 1 | sed -n \
    's/^"cwd"[[:space:]]*:[[:space:]]*"\([^"]*\)"$/\1/p')
  case "$CWD" in
    /*) case "$CWD" in *'\'*) CWD= ;; esac ;;
    *) CWD= ;;
  esac
}
# 0 when the event's folder can be read and has no DATA.md file there.
no_data_md() { [ -n "$CWD" ] && [ ! -f "$CWD/DATA.md" ]; }

# SessionStart takes the session's baselines (contracts, metrics, ignores,
# the user's config) before the agent does anything. Only a project with a
# DATA.md in the payload's cwd (the folder the checker reads it from) gets
# them then; anywhere else stop here, before the uv start-up, and the first
# later hook event takes them. When the cwd can't be read, it goes on. The
# first "cwd" is the payload's own (harnesses put it before tool input).
# SessionStart never prints anything: what it prints goes into the agent's
# context, so even "the checker couldn't start" waits for the next event.
SESSION_START=
case "$PAYLOAD" in
  *SessionStart*)
    if printf '%s' "$PAYLOAD" | grep -qE \
        '"(hook_event_name|hookEventName)"[[:space:]]*:[[:space:]]*"SessionStart"'
    then
      SESSION_START=1
      payload_cwd
      no_data_md && exit 0
    fi ;;
esac

# Shell commands (Claude Code's Bash, Muse's bash) fire this hook too, and
# most write no file. The checker reads only `>`/`>>` redirects and `tee`
# from them, so a command with neither can't write anything it checks:
# stop here, before the uv start-up (about 0.7 s). Redirects the checker
# ignores (`2>…`, `>&2`, `> /dev/null`) are dropped first. Only the part
# before the tool's output is looked at, when the command comes first.
# A command that names sqlite3 or duckdb also goes on (the checker then
# runs the result checks on the query it ran) when hook_result_checks is
# set true (DATA.md first, then the user config), or, when neither sets
# it false, when DATA.md declares a SQLite connection. DuckDB isn't let
# through by default: the plugin's own engine doesn't install DuckDB (an
# extra), so the hook usually couldn't check it. Only the first tq-config
# block counts, and only a line there that starts with the key. Anywhere else it still stops here.
# When the payload's cwd can't be read, it goes on.
case "$PAYLOAD" in
  *'"tool_name":"Bash"'*|*'"tool_name": "Bash"'*|\
  *'"tool_name":"bash"'*|*'"tool_name": "bash"'*)
    HEAD=${PAYLOAD%%\"tool_response\"*}
    case "$HEAD" in *'"tool_input"'*) ;; *) HEAD=$PAYLOAD ;; esac
    HEAD=$(printf '%s' "$HEAD" | sed -E \
      -e 's/(^|[^0-9])[2-9]>>?/\1/g' -e 's/>>?&[0-9-]//g' \
      -e 's#(^|[^0-9])(1|&)?>>?[[:space:]]*/dev/null([[:space:];|&)"\\]|$)#\1\3#g')
    case "$HEAD" in
      *'>'*|*'\u003e'*|*'\u003E'*|*tee*) ;;
      *sqlite3*|*duckdb*)
        payload_cwd
        CFG="${XDG_CONFIG_HOME:-${HOME:+$HOME/.config}}/truequery/config.yaml"
        case "$CWD" in
          '') ;;
          *) # The first tq-config block of DATA.md, as the checker reads it
             # (only a regular file: never wait on a pipe of that name).
             D=
             [ -f "$CWD/DATA.md" ] && D=$(awk \
               'f && /^```/ {exit} f {print} /```tq-config\r?$/ {f=1}' \
               "$CWD/DATA.md" 2>/dev/null)
             T='(true|True|TRUE|yes|Yes|YES|on|On|ON)'
             F='(false|False|FALSE|no|No|NO|off|Off|OFF)'
             ON="^hook_result_checks:[[:space:]]*$T([[:space:]#]|\$)"
             OFF="^hook_result_checks:[[:space:]]*$F([[:space:]#]|\$)"
             Q="[\"']?"
             KIND="kind$Q[[:space:]]*:[[:space:]]*${Q}sqlite$Q([[:space:],}]|\$)"
             if printf '%s\n' "$D" | grep -qE "$ON"; then :
             elif printf '%s\n' "$D" | grep -qE "$OFF" \
                  || grep -qsE "$OFF" "$CFG"; then exit 0
             elif grep -qsE "$ON" "$CFG" || printf '%s\n' "$D" | grep -qE "$KIND"
             then :
             else exit 0
             fi ;;
        esac ;;
      *) exit 0 ;;
    esac ;;
esac
run() { printf '%s' "$PAYLOAD" | "$@" hook --harness auto; }
# The interpreter, by its full path, looked up from the plugin folder (see
# search_path for the PATH it reads). With none yet, uv gets one as
# `uv run --python ">=3.11"` always did (a download, when the user's uv
# settings allow it), from the plugin folder too.
# The interpreter search (`uv python find`, and uv getting a Python) reads
# PATH: search_path gives it the PATH it reads.
search_path() (
  # PATH for the interpreter search, without the project's own folders
  # (its root: the nearest folder above the current one that holds .git,
  # below the home folder, else the current folder) and without an
  # activated environment's folders, compared by where each really is
  # (links resolved, no fork); relative and missing entries go too. The
  # user's other Pythons stay.
  set -f
  home=$(cd -P -- "${HOME:-/nonexistent}" 2>/dev/null && pwd)
  here=$(pwd -P 2>/dev/null)
  up=$here
  while [ -n "$up" ] && [ "$up" != "$home" ]; do
    if [ -e "$up/.git" ]; then here=$up; break; fi
    up=${up%/*}
  done
  case "${home:-/nonexistent}/" in "$here"/*) here= ;; esac
  [ "$here" = / ] && here=
  venv=; [ -n "$VIRTUAL_ENV" ] && venv=$(cd -P -- "$VIRTUAL_ENV" 2>/dev/null && pwd)
  conda=; [ -n "$CONDA_PREFIX" ] && conda=$(cd -P -- "$CONDA_PREFIX" 2>/dev/null && pwd)
  out=; IFS=:
  for d in $PATH; do
    case "$d" in /*) ;; *) continue ;; esac
    cd -P -- "$d" 2>/dev/null || continue
    r=${PWD%/}
    for prefix in "$venv" "$conda" "$here"; do
      [ -n "$prefix" ] || continue
      case "$r/" in "${prefix%/}"/*) continue 2 ;; esac
    done
    out=${out:+$out:}$d
  done
  printf '%s' "$out"
)
find_py() {
  ( UVBIN=$(command -v uv) && SP=$(search_path) && cd "$ROOT" \
      && unset VIRTUAL_ENV CONDA_PREFIX && PATH=$SP \
      && "$UVBIN" python find --system ">=3.11" ) 2>/dev/null | tr -d '\r'
}
python_path() {
  PY=$(find_py)
  if [ -z "$PY" ]; then
    ( UVBIN=$(command -v uv) && SP=$(search_path) && cd "$ROOT" \
        && unset VIRTUAL_ENV CONDA_PREFIX && PATH=$SP \
        && "$UVBIN" run --quiet --no-project --python ">=3.11" \
             python -I -c '' ) >/dev/null 2>&1 </dev/null
    PY=$(find_py)
  fi
  [ -n "$PY" ]
}
# --project: uv's settings come from the plugin folder, not the project.
uvrun() { uv run --quiet $OFFLINE --project "$ROOT" --no-project \
            --python "$PY" --with-editable "$ROOT/engine" "$@"; }
own() { uvrun -- truequery "$@"; }
# Offline first: uv's cache has everything after the first run, and an
# online start asks the package index again each time its pages expire.
# Online only when the offline start can't (the first run, or a plugin
# update that needs a new dependency).
started() { uvrun -- python -I -B -c "import truequery" </dev/null; }

if command -v uv >/dev/null 2>&1 && [ -f "$ROOT/engine/pyproject.toml" ]; then
  # When the checker couldn't start, the line says so once per session: a
  # marker folder in the user's cache (mkdir never follows a link); with
  # no session id or no cache folder, every time. While the marker is
  # under 5 minutes old, later events try only the quick offline start,
  # not the slow online one or getting a Python.
  SID=$(printf '%s' "$PAYLOAD" | grep -oE \
    '"(session_id|sessionId|conversationId)"[[:space:]]*:[[:space:]]*"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}"' \
    | head -n 1 | sed 's/.*"\([^"]*\)"$/\1/')
  MARKS= MARK=
  if [ -n "$SID" ] && [ -n "$CACHE_HOME" ]; then
    MARKS="$CACHE_HOME/truequery/start-failed"
    MARK="$MARKS/$SID"
  fi
  if [ -n "$MARK" ] && [ -d "$MARK" ] \
      && [ -n "$(find "$MARK" -prune -mmin -5 2>/dev/null)" ]; then
    PY=$(find_py)
    OFFLINE=--offline
    [ -n "$PY" ] && started >/dev/null 2>&1 && { run own; exit 0; }
    exit 0
  fi
  WHY=
  if python_path; then
    OFFLINE=--offline
    if started >/dev/null 2>&1; then
      run own
      exit 0
    fi
    OFFLINE=
    if ERR=$(started 2>&1 >/dev/null); then
      run own
      exit 0
    fi
    case "$ERR" in
      *etch*|*onnect*|*etwork*|*request*|*dns*|*DNS*|*imed\ out*|*TLS*|*ertificate*)
        WHY="the first run needs the package index once (to fetch two dependencies into uv's cache) and couldn't reach it. Check the network or proxy; after one run it starts offline" ;;
      *)
        WHY="uv couldn't set up its environment (uv older than 0.4.16 can't: update it). Run $ROOT/bin/truequery --version in a terminal to see uv's error" ;;
    esac
  else
    WHY="uv found no Python 3.11 or newer. Install one (for example: uv python install 3.12), then start a new session"
  fi
  [ -n "$SESSION_START" ] && exit 0
  if [ -n "$MARK" ]; then
    if [ -d "$MARK" ]; then
      touch "$MARK" 2>/dev/null  # said already: wait 5 minutes again
      exit 0
    fi
    mkdir -p "$MARKS" 2>/dev/null
    # Markers of sessions over a week old go.
    find "$MARKS" -mindepth 1 -maxdepth 1 -type d -mtime +7 \
      -exec rmdir {} + 2>/dev/null
    mkdir "$MARK" 2>/dev/null || exit 0
  fi
  echo "[TrueQuery] the checker couldn't start, so nothing was checked, and later edits this session won't be either until it can: $WHY."
  exit 0
fi
if command -v truequery >/dev/null 2>&1; then
  run truequery
  exit 0
fi
[ -n "$SESSION_START" ] && exit 0
if [ -f "$ROOT/engine/pyproject.toml" ]; then
  echo "[TrueQuery] the checker couldn't start, so nothing was checked. It runs with uv (https://docs.astral.sh/uv/), and its first run needs internet once to fetch two dependencies. The /truequery skill still works without it."
else
  echo "[TrueQuery] the checker is not installed, so nothing was checked. Install it from your TrueQuery clone with: uv tool install <clone>/plugin/engine (the /truequery skill still works without it)."
fi
exit 0
