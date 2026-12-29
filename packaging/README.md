# Packaging: one source, a package for each agent

TrueQuery ships to several coding agents. Each wants its own package
format, but they all carry the same things: the skill, the checker's MCP
server and, where the agent has them, hooks. This folder holds that one
source and a target per agent; one command builds every package.

```sh
python tools/build_packages.py              # build every package, then run each agent's validator
python tools/build_packages.py --check      # compare with the committed packages; writes nothing
python tools/build_packages.py --target codex --target cortex
```

## Where things are

| Path | What it is |
|---|---|
| `source/manifest.yaml` | Name, display name, short and long description, author, links, license, keywords |
| `source/mcp.yaml` | The MCP server, agent-neutral (`uvx --from truequery==<version> truequery mcp`) |
| `source/hooks.yaml` | The three moments TrueQuery hooks into, and each agent's event and tool names |
| `../plugin/skills/truequery/` | The skill. `tools/generate_skill.py` writes it; the build only copies it |
| `../plugin/engine/src/truequery/__init__.py` | The version. Nothing else holds it by hand |
| `build.py` | The shared code: the source, the loader, write helpers, build and `--check` |
| `targets/<name>/` | One agent each: `target.py`, its templates, `SOURCES.md` (the docs its format comes from) |
| `targets/README.md` | The interface a target implements |

## What gets built

| Agent | Package | Validator |
|---|---|---|
| Claude Code | `plugin/.claude-plugin/plugin.json`, `plugin/hooks/hooks.json` | `claude plugin validate` |
| Muse Code | the same two files (Muse reads the Claude Code plugin) | `muse plugins validate` |
| Codex | `packages/codex/` | none exists |
| Cortex Code | `packages/cortex/` | `cortex plugin validate` |
| Antigravity | `packages/antigravity/` (skill, MCP server, and `hooks.json`: checks edits and `run_command` SQLite/DuckDB queries and sends open findings back at Stop, re-checking edits in continued turns up to the engine's chain limit; does not block edits) | `agy plugin validate` |

Claude Code and Muse Code install `./plugin` from this repo's marketplace,
and keep running the plugin's own engine. Every other package runs the
engine from PyPI, pinned to the version it was built with.

## Changing something

- Text, links or keywords: edit `source/manifest.yaml`, run the build,
  commit what changed.
- A release, in this order:
  1. bump the version in `plugin/engine/src/truequery/__init__.py` and
     `plugin/engine/pyproject.toml` (not `plugin.json`: the build writes it);
  2. `python tools/generate_registry.py && python tools/generate_skill.py`
     (the skill's "ships with" line takes the engine's version);
  3. `python tools/build_packages.py`: `plugin.json` and every package take
     the new version and the stamped skill;
  4. `python tools/build_packages.py --check` and the tests: no diff.
- The skill: edit `plugin/skills/truequery/SKILL.md` (or the standard),
  run `tools/generate_skill.py`, then the build.

CI's `packages` job runs `--check` and fails when a committed package
differs from a fresh build.
