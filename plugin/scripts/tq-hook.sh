#!/bin/sh
# TrueQuery plugin hook shim. It runs the checker that ships with this
# plugin, so a plugin update can never leave an old checker behind:
#   1. this plugin's own engine via uv, installed editable: it always runs
#      the code in this plugin folder, never a stale cached build;
#   2. else whatever `truequery` is on PATH, told which version the plugin
#      expects (it then asks the user to upgrade, once per session);
#   3. else one line saying why nothing was checked.
# It never breaks a session: it always exits 0. It calls `truequery`, never
# the short `tq` alias, which other tools also use. The plugin root comes
# from CLAUDE_PLUGIN_ROOT (Muse also sets MUSE_PLUGIN_ROOT), else this
# script's own location.
ROOT="${CLAUDE_PLUGIN_ROOT:-${MUSE_PLUGIN_ROOT:-$(CDPATH= cd -- "$(dirname -- "$0")/.." 2>/dev/null && pwd)}}"
WANT=$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
  "$ROOT/.claude-plugin/plugin.json" 2>/dev/null | head -n 1)
TRUEQUERY_PLUGIN_VERSION="$WANT"
export TRUEQUERY_PLUGIN_VERSION
# Bytecode goes to a cache, never into the plugin folder. Some agents run
# hooks with a cleared environment and no HOME: use a temp dir then.
CACHE_HOME="${XDG_CACHE_HOME:-${HOME:+$HOME/.cache}}"
[ -n "$CACHE_HOME" ] || CACHE_HOME="${TMPDIR:-/tmp}/truequery-cache"
PYTHONPYCACHEPREFIX="$CACHE_HOME/truequery/pycache"
export PYTHONPYCACHEPREFIX

# Read the hook event once, so a failed attempt can't swallow it.
PAYLOAD=$(cat)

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
      CWD=$(printf '%s' "$PAYLOAD" | grep -oE \
        '"cwd"[[:space:]]*:[[:space:]]*"[^"]*"' | head -n 1 | sed -n \
        's/^"cwd"[[:space:]]*:[[:space:]]*"\([^"]*\)"$/\1/p')
      case "$CWD" in
        ''|*'\'*) ;;
        *) [ -f "$CWD/DATA.md" ] || exit 0 ;;
      esac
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
        CWD=$(printf '%s' "$PAYLOAD" | sed -n \
          's/.*"cwd"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)
        CFG="${XDG_CONFIG_HOME:-${HOME:+$HOME/.config}}/truequery/config.yaml"
        case "$CWD" in
          ''|*'\'*) ;;
          *) # The first tq-config block of DATA.md, as the checker reads it.
             D=$(awk 'f && /^```/ {exit} f {print} /```tq-config\r?$/ {f=1}' \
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
own() { uv run --quiet --no-project --python ">=3.11" \
          --with-editable "$ROOT/engine" -- truequery "$@"; }

# First run fetches sqlglot/pyyaml once; later runs are cached and offline.
if command -v uv >/dev/null 2>&1 && [ -f "$ROOT/engine/pyproject.toml" ] \
    && own --version >/dev/null 2>&1; then
  run own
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
