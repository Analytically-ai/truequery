# Antigravity: sources for the plugin format

All read and verified on 2026-12-24 against Antigravity CLI (`agy` 1.6.4)
and its official customization documentation.

| What | Source |
|---|---|
| Native plugin directory layout (`plugin.json` at plugin root, `mcp_config.json`, `hooks.json`, `skills/<name>/SKILL.md`, `rules/AGENTS.md`) and manifest fields (`name`, `version`, `description`, `author` with `name`/`url`, `homepage`, `repository`, `license`, `keywords`; verified zero warnings with `agy plugin validate --strict`) | `agy` 1.6.4 built-in customization guide (`agy-customizations/docs/plugins.md`), Antigravity docs (`https://antigravity.google/docs/plugins`, `https://antigravity.google/docs/cli/reference.md`) |
| Plugin validator (`agy plugin validate [target] [--strict] [--json]`): checks manifest, skills, MCP config, hooks, and flags skipped/ignored files or fields; exits non-zero on errors, or warnings with `--strict`; supports GitHub subfolder URLs `https://github.com/<owner>/<repo>/tree/<branch>/<path>` | `agy plugin validate --help` (`agy` 1.6.4, read 2026-12-24) |
| MCP server configuration (`mcp_config.json` with `mcpServers.<name>.command`, `args`; stdio servers inherit the agent's environment and do not expand `${env:VAR}` placeholders — verified with `agy plugin validate --strict` on `agy` 1.6.4) | `agy` 1.6.4 built-in customization guide (`agy-customizations/docs/mcp_servers.md`), Antigravity docs (`https://antigravity.google/docs/mcp`) |
| Skills layout (`skills/<name>/SKILL.md` with YAML frontmatter `name` and `description`) | `agy` 1.6.4 built-in customization guide (`agy-customizations/docs/skills.md`) |
| Native plugin lifecycle hooks (`hooks.json` at plugin root, camelCase protojson payloads for `SessionStart`, `PostToolUse`, `Stop`; `rootConversationId`, `conversationId`, `cwd`, `workspacePaths`, `toolCall.{name,args}`, `result`, `continuationActive`; `Stop` returns `{"decision": "continue", "reason": "..."}` or `{}`; `PostToolUse` returns `{}` or `{"overwriteResult": "..."}`; `SessionStart` returns `{}` or `{"injectSteps": ...}`) | `agy` 1.6.4 built-in customization guide (`agy-customizations/docs/hooks.md`), Antigravity docs (`https://antigravity.google/docs/hooks`, read 2026-12-24) |

## Choices, and what the format can't express yet

- **Minimal W1-4 step 1 scope:** Manifest (`plugin.json`), skill
  (`skills/truequery/`), MCP server (`mcp_config.json`), and fallback
  launchers (`bin/truequery`, `bin/truequery.cmd`, `.gitattributes`).
  Everything runs the published engine from PyPI via
  `uvx --from truequery==<version>`.
- **No `env` block in `mcp_config.json`:** Probed with `agy plugin validate
  --strict` on `agy` 1.6.4: `${env:VAR}` is not expanded in Antigravity MCP
  configs (it raises a warning and passes the literal string); stdio MCP
  servers inherit the agent's environment directly, so env vars are omitted.
- **No `logo` asset yet:** `agy plugin validate --strict` emits a single
  informational note (not a warning or error) that no `logo` field is set.
  Left unset until a shared plugin icon exists (same as Codex).
- **Native plugin `hooks.json`:** Built from `packaging/source/hooks.yaml`'s
  `antigravity` entry at `<plugin_root>/hooks.json`. `SessionStart` takes
  baselines; `PostToolUse` checks edited SQL/Python files statically and runs
  local SQLite/DuckDB result checks after `run_command`, appending findings to
  the tool's `result` via `overwriteResult`; `Stop` sends the turn back
  (`decision: "continue"`) when findings remain open, re-checking edits in a
  continued turn (`continuationActive: true`) bounded by the engine's chain
  limit (`MAX_CHAIN`). Hooks do not block edits or alter tool arguments
  (`PreToolUse` is not used).
- **`displayName` in `plugin.json`:** Included from `source/manifest.yaml`
  and verified with `agy plugin validate --strict`.
- **Validator:** `agy plugin validate packages/antigravity --strict` is run
  by `validate()`. On machines where `agy` is not on PATH (such as Linux CI),
  `pk.run_validator` returns `skipped: agy not installed` (never a pass).
