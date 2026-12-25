# Codex: sources for the plugin format

All read 2026-12-24 (raw `.md` pages; `developers.openai.com/codex/plugins`
now redirects to `learn.chatgpt.com/docs/plugins`). Where the docs were
silent, the openai/codex source on `main` (latest release `rust-v0.180.0`,
2026-12-23) was read: those facts are marked "source, not docs".

| What | Source |
|---|---|
| Two layouts: portable Agent Plugins (root `plugin.json` with `$schema`, `mcp.json`) and the Codex compatibility layout (`.codex-plugin/plugin.json`, `.mcp.json`, `skills/`, `hooks/`); "The current scaffold uses the Codex compatibility layout"; compatibility manifests "remain supported" | https://developers.openai.com/plugins/build/plugins.md ("Package your plugin") |
| Compatibility manifest fields: `name`, `version`, `description`, `author.name` required for Codex; `skills` (`"./skills/"`), `mcpServers` (`"./.mcp.json"`), `interface` (`displayName`, `shortDescription` ("at most 30 characters"), `longDescription`, `developerName`, `category`, `capabilities`, `websiteURL`, `composerIcon`, `logo`) | https://developers.openai.com/plugins/deploy/submission.md |
| Hooks in a compatibility manifest (`"hooks": "./hooks/hooks.json"`), events (`SessionStart`, `PostToolUse`, `Stop`, …), handler shape, tool names (`apply_patch` with the patch in `tool_input.command`; shell as `Bash`), Stop's `{"decision": "block", "reason": …}`, hook trust with `/hooks`, `PLUGIN_ROOT` and `CLAUDE_PLUGIN_ROOT` in hook environments | https://learn.chatgpt.com/docs/hooks.md |
| Skills: `skills/<name>/SKILL.md` with `name` and `description`; since 0.176.0 the model sees only names and locations | https://learn.chatgpt.com/docs/build-skills.md, https://developers.openai.com/plugins/build/skills.md |
| MCP server fields `command`, `args`, `env`, `env_vars` (forward a variable by name) | https://learn.chatgpt.com/docs/extend/mcp.md?surface=cli; a plugin's `.mcp.json` entry is read into the same config as `config.toml` (source, not docs: `codex-rs/codex-mcp/src/plugin_config.rs`) |
| Marketplace: `$REPO_ROOT/.agents/plugins/marketplace.json` (also a legacy `.claude-plugin/marketplace.json`), entry `source: {source: local, path: "./…"}` relative to the marketplace root, `policy`, `category`; `codex plugin marketplace add <owner/repo>`, then `codex plugin add <plugin>@<marketplace>` | https://developers.openai.com/plugins/build/plugins.md, https://learn.chatgpt.com/docs/developer-commands?surface=cli; first marketplace file found wins, `.agents/…` before `.claude-plugin/…` (source, not docs: `core-plugins/src/marketplace.rs`) |
| Validator | None: `codex plugin` has `add`, `list`, `marketplace`, `remove`; no `validate` in the docs or the source |

## Choices, and what the format can't express

- **Compatibility layout, not portable.** Only it documents hooks in the
  manifest and `env_vars`; the portable `mcp.json` takes literal `env`
  values only, and a value is never written into a package.
- **No marketplace file yet.** Codex reads `.agents/plugins/marketplace.json`
  at the repo root, outside W1-2's folders. Until one exists, Codex
  probably reads `.claude-plugin/marketplace.json` and installs `./plugin`,
  the Claude Code plugin (read from the source, not tested). W1-3 adds the
  file and tests the install.
- **No icon.** The docs call `interface.composerIcon` and `interface.logo`
  required for Codex packages; whether a local install enforces it is for
  W1-3's live install to show. There is no approved TrueQuery icon.
- **No slash commands.** Codex plugins carry skills, not commands. The
  skill's `commands/*.md` are plain files the skill reads; nothing needs a
  command slot.
- **Hooks need trust.** Codex runs a plugin's hooks only after the user
  trusts them with `/hooks`; each package update asks again.
- **No validator.** `validate()` says so; it never reports a pass.
