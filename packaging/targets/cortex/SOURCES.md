# Cortex Code: sources for the plugin format

All read 2026-12-24 (Snowflake's docs call the product "CoCo"; newest
changelog entry 1.2.70, 2026-12-11).

| What | Source |
|---|---|
| Manifest at `.cortex-plugin/plugin.json` (or `.claude-plugin/plugin.json`; "If both are present, `.cortex-plugin` wins"); fields `name` (required, lowercase kebab-case), `description`, `version`, `author` (`name`, `url`), `commands`, `skills`, `agents`, `hooks`, `mcpServers`, `requiresSandbox`; `./skills` and `./.mcp.json` picked up by default | https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-plugins |
| Install sources: `cortex plugin install owner/repo`, `github:owner/repo@branch`, a Git URL; `cortex plugin validate [target]` | https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-plugins |
| MCP server entry shape (`type: stdio`, `command`, `args`, `env`), `${VAR}` expanded from the environment | https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-mcp, https://docs.snowflake.com/en/user-guide/cortex-code/extensibility |
| Plugin MCP servers start turned off until the user turns them on in `/mcp` (1.2.46) | https://docs.snowflake.com/en/user-guide/cortex-code/changelog.md |
| Skills: `skills/<name>/SKILL.md` with `name`, `description` | https://docs.snowflake.com/en/user-guide/cortex-code/extensibility |
| Hooks: events (`SessionStart`, `PostToolUse`, `Stop`, …), `hooks/hooks.json` shape, lowercase tool names (`edit`, `write`, `bash`), payload fields, exit 2 / `decision: block`; Stop "Can block: No" | https://docs.snowflake.com/en/user-guide/cortex-code/extensibility, https://docs.snowflake.com/en/user-guide/cortex-code/tools |
| Desktop differences (hooks in `.hooks.json`; `owner/repo/<path>` installs) | https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-desktop/plugins, https://docs.snowflake.com/en/user-guide/cortex-code/cortex-code-desktop/hooks |

## Choices, and what the format can't express

- **No hooks in this package yet.** The engine has no Cortex harness
  (`truequery hook --harness` takes claude, codex, muse), and the CLI docs
  say a Stop hook can't send the turn back. W1-5 decides and adds them;
  `hooks.yaml` already holds Cortex's event and tool names.
- **No plugin-root variable is documented** (`CORTEX_PROJECT_DIR` only), so
  nothing in the package refers to its own folder: the MCP server runs
  `uvx` from PyPI.
- **Install from a sub-folder isn't documented for the CLI.** The docs'
  `cortex plugin install owner/repo` reads the repository root. Whether
  `Analytically-ai/truequery` can point at `packages/cortex/` is W1-5's
  live test.
- **The MCP server starts turned off** after install: the install page (W1-7)
  must say to turn it on in `/mcp`.
- **Validator:** `cortex plugin validate` exists; Cortex Code isn't
  installed on this Mac, so `validate()` reports "skipped: cortex not
  installed" (never a pass).
