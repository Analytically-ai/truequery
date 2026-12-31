# Claude Code: sources for the plugin format

| What | Source | Read |
|---|---|---|
| `plugin.json` fields (`name` required; `version`, `description`, `author.name`, `homepage`, `repository`, `license`, `keywords`), standard layout (`.claude-plugin/plugin.json`, `skills/<name>/SKILL.md`, `hooks/hooks.json`, `bin/` on the Bash tool's PATH), `${CLAUDE_PLUGIN_ROOT}` in hook commands, `claude plugin validate` | https://code.claude.com/docs/en/plugins-reference | 2026-12-24 |
| The validator itself | `claude plugin validate ./plugin` (Claude Code 2.1.358): "Validation passed" | 2026-12-24 |

What the format can't express, and what we did:

- Nothing missing for TrueQuery: skill, hooks (SessionStart, PostToolUse,
  Stop) and `bin/` all have a place.
- An MCP server could go in `plugin.json` (`mcpServers`) or `.mcp.json`,
  but the plugin has never shipped one, so the build adds none: an
  installed plugin keeps starting exactly what it started before.
- The validator warns that claude.ai refuses plugins with `bin/`, and that
  there is no icon. Both were true before W1-2 and are unchanged.
