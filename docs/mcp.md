# TrueQuery MCP server

This needs `truequery` `0.3.0b1` or later (a pre-release, so pin the version when installing with `pip` or `uvx`).

`truequery mcp` runs a local, read-only Model Context Protocol (MCP) server over stdio. It exposes the same deterministic engine as the TrueQuery CLI to any agent that speaks MCP, with zero extra dependencies beyond the core package (`sqlglot` and `pyyaml`).

If you already use the TrueQuery plugin in Claude Code or Muse Code, you do not need MCP as well — the plugin already runs the same CLI and hooks directly.

## What the tools do

Every tool runs the same code as its CLI command and returns the same plain-text output, with the status in plain words on the first line. Findings are returned as normal tool output (`isError: false`); `isError: true` is reserved for invalid arguments, paths outside the project root, or unexpected crashes. Responses are capped at 50,000 characters with a truncation note explaining how to narrow the call.

| Tool | CLI equivalent | Arguments | What it does |
|---|---|---|---|
| `truequery_context` | `truequery context` | `target` (optional path) | Reads `DATA.md`, stack, dialect, and contracts (scoped to `target` when given). Starts by naming the root folder it is using. |
| `truequery_detect` | `truequery detect` | `paths` (list, at least one) | Runs static SQL and pandas checks on the given files or folders. |
| `truequery_review` | `truequery review` | `paths` (optional list), `data` (bool, default `false`) | Runs a full review and prints the TrueQuery receipt. Set `data: true` to also verify local data files read-only against contracts. |
| `truequery_rules` | `truequery rules` | `slug` (optional), `all` (bool, default `false`) | Lists checker rules and effective settings, or shows one practice record with its rationale, fix, and executable proof. Never changes rule settings. |
| `truequery_verify` | `truequery verify` | `datasets` (optional list) | Verifies local CSV, JSONL, JSON, Parquet, SQLite, or DuckDB data read-only against `contracts/*.yaml`. |

Commands that write project files or change machine setup (`init`, `scaffold`, `setup`, `install`, `uninstall`, `ignore add`, `hook`, `contract validate`, `status`, and `rules set`) are not exposed through MCP and stay on the CLI.

## Setup by client

Run `truequery mcp --print-config <client>` to print the exact block pinned to your installed version without modifying any file. Every client below is **Early access** until verified in a live session.

### Claude Code — Early access

Docs: <https://code.claude.com/docs/en/mcp> (checked 2026-11-28)

For Claude Code users without the TrueQuery plugin, add the server from the CLI (project/local scope; add `--scope user` for user scope):

```sh
claude mcp add --transport stdio truequery -- uvx --from truequery==0.3.0b1 truequery mcp
```

Or with a `pip`-installed `truequery`:

```sh
claude mcp add --transport stdio truequery -- truequery mcp
```

Or paste into project `.mcp.json` (or user `~/.claude.json`; uses the folder Claude Code starts the server in, or pass `--root <dir>`):

```json
{
  "mcpServers": {
    "truequery": {
      "command": "uvx",
      "args": [
        "--from",
        "truequery==0.3.0b1",
        "truequery",
        "mcp"
      ]
    }
  }
}
```

### Cursor — Early access

Docs: <https://cursor.com/docs/mcp> (checked 2026-11-28)

Paste into project `.cursor/mcp.json` (or user `~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "truequery": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "--from",
        "truequery==0.3.0b1",
        "truequery",
        "mcp",
        "--root",
        "${workspaceFolder}"
      ]
    }
  }
}
```

With `pip`-installed `truequery`, set `"command": "truequery"` and `"args": ["mcp", "--root", "${workspaceFolder}"]`.

### VS Code (GitHub Copilot) — Early access

Docs: <https://code.visualstudio.com/docs/agent-customization/mcp-servers> (checked 2026-11-28)

Paste into workspace `.vscode/mcp.json`, or into your VS Code user profile's `mcp.json` (open via Command Palette: `MCP: Open User Configuration`). Both VS Code scopes use top-level `servers`:

```json
{
  "servers": {
    "truequery": {
      "type": "stdio",
      "command": "uvx",
      "args": [
        "--from",
        "truequery==0.3.0b1",
        "truequery",
        "mcp",
        "--root",
        "${workspaceFolder}"
      ]
    }
  }
}
```

For user-wide GitHub Copilot CLI config (`~/.copilot/mcp-config.json`), use top-level `mcpServers` instead of `servers`. With `pip`-installed `truequery`, set `"command": "truequery"` and `"args": ["mcp", "--root", "${workspaceFolder}"]`.

### Codex — Early access

Docs: <https://developers.openai.com/codex/mcp> (checked 2026-11-28)

Paste into project `.codex/config.toml` (trusted projects) or user `~/.codex/config.toml` (or run `codex mcp add truequery -- uvx --from truequery==0.3.0b1 truequery mcp`). Uses the folder Codex starts the server in; pass `--root <dir>` if needed:

```toml
[mcp_servers.truequery]
command = "uvx"
args = ["--from", "truequery==0.3.0b1", "truequery", "mcp"]
```

With `pip`-installed `truequery`, set `command = "truequery"` and `args = ["mcp"]`.

### Antigravity (IDE and CLI) — Early access

Docs: <https://antigravity.google/docs/mcp> (checked 2026-11-28)

Antigravity (CLI: `agy`) replaced Gemini CLI; `truequery mcp --print-config gemini` works as an alias for `antigravity`. Paste into workspace `.agents/mcp_config.json` or global `~/.gemini/config/mcp_config.json` (Windows: `%USERPROFILE%\.gemini\config\mcp_config.json`). Uses the folder Antigravity starts the server in; pass `--root <dir>` if needed:

```json
{
  "mcpServers": {
    "truequery": {
      "command": "uvx",
      "args": [
        "--from",
        "truequery==0.3.0b1",
        "truequery",
        "mcp"
      ]
    }
  }
}
```

With `pip`-installed `truequery`, set `"command": "truequery"` and `"args": ["mcp"]`.

### Windsurf — Early access

Docs: <https://docs.windsurf.com/windsurf/cascade/mcp> (checked 2026-11-28)

Paste into user `~/.codeium/windsurf/mcp_config.json` (Windows: `%USERPROFILE%\.codeium\windsurf\mcp_config.json`). Uses the folder Windsurf starts the server in; pass `--root <dir>` if needed:

```json
{
  "mcpServers": {
    "truequery": {
      "command": "uvx",
      "args": [
        "--from",
        "truequery==0.3.0b1",
        "truequery",
        "mcp"
      ]
    }
  }
}
```

With `pip`-installed `truequery`, set `"command": "truequery"` and `"args": ["mcp"]`.

## The project root and what can be written

- `truequery mcp [--root DIR]` defaults to the working directory the client starts the server in.
- Every path argument is resolved with `os.path.realpath` and verified with `os.path.commonpath` to stay inside the root, including symlinks. Paths starting with `-` or escaping the root are refused.
- Walked files are jailed too: when `truequery_review`, `truequery_detect`, or `truequery_context` walks a folder under the root, any symlinked file whose real path resolves outside the root is never read; it is skipped and listed under `Not checked` (`outside the project root`).
- If the root contains no project files (`DATA.md`, `contracts/`, `dbt_project.yml`, `.sql`, or `.py`), the tool says so and explains how to pass `--root`.

Files a tool can write (verified from the code):

- `truequery_context`, `truequery_detect`, `truequery_rules`, and `truequery_review` (with `data: false`): **writes nothing**.
- `truequery_verify` and `truequery_review` (with `data: true`): writes **only** TrueQuery's own audit log under `<root>/.truequery/`:
  - `<root>/.truequery/.gitignore` (created or updated to ignore `evidence.jsonl` and `evidence.jsonl.1`);
  - `<root>/.truequery/evidence.jsonl` (appended with this run's verification records);
  - `<root>/.truequery/evidence.jsonl.1` (created when `evidence.jsonl` rotates past 5 MB).

No MCP tool ever writes to `DATA.md`, `contracts/`, `metrics/`, `.truequery/ignores.json`, or your code.

## What it never does

- **No network calls.** The server communicates only over stdin/stdout and never imports remote database drivers or opens sockets.
- **No remote database connections.** `truequery_verify` and `truequery_review` (`data: true`) read only local files and local SQLite/DuckDB databases declared in `contracts/*.yaml`.
- **No model calls.** Every check is deterministic Python (`sqlglot` and `ast`).

## Protocol versions

Transport: stdio, newline-delimited JSON-RPC 2.0, UTF-8, LF-only (`\n`, never `\r\n`). Real stdout is reserved exclusively for JSON-RPC frames; `sys.stdout` is redirected to `sys.stderr` while the server runs.

Supported MCP protocol versions (spec checked 2026-11-28 at <https://modelcontextprotocol.io/specification/2026-07-28>):

- **Stateless (`2026-07-28`):** supports `server/discover` and per-request `params._meta["io.modelcontextprotocol/protocolVersion"]` without an `initialize` handshake. An unsupported `_meta` protocol version returns JSON-RPC error `-32022` with `data.supported`.
- **Handshake (`2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`):** echoes any supported version requested in `initialize`, or answers with `2025-11-25` when the client requests an unrecognized version.
- **Feature gating:** tool `annotations` (`readOnlyHint: true`, `openWorldHint: false`, `idempotentHint: true`) are included on `2025-03-26` and later, and omitted on `2024-11-05`.
- **Capabilities advertised:** `{"tools": {}}` only (no resources, prompts, or sampling).

## Measured timings

Measured on `macOS-26.6.2-arm64` (Apple Silicon), Python `3.12.12`, against a local editable install (5 runs each; excludes `uvx` environment resolution):

- **Cold start** (process spawn to `initialize` response): **84.9 ms median** (range 84.1–90.8 ms).
- **Warm `truequery_review`** on `examples/shop`: **131.9 ms median** (range 130.2–133.1 ms).

## Live verification steps (Claude Code)

To verify `truequery mcp` live in Claude Code without the TrueQuery plugin:

1. Create a scratch project folder (or copy `examples/shop`) with the TrueQuery plugin disabled in its project settings.
2. Register the server from that folder:
   ```sh
   claude mcp add --transport stdio truequery -- truequery mcp --root "$(pwd)"
   ```
3. Run `claude mcp list` and confirm `truequery` connects (no model call needed).
4. Start one short Claude Code session in that folder and call each of the five tools: `truequery_context`, `truequery_detect`, `truequery_review`, `truequery_rules`, and `truequery_verify`.
5. Remove the test registration when done (`claude mcp remove truequery`).

## Troubleshooting

- **`uvx` not found:** install `uv` (<https://docs.astral.sh/uv/>), or install TrueQuery with `pip install --pre "truequery==0.3.0b1"` and use the `"command": "truequery"` form shown above.
- **Wrong project root:** if a tool reports no project files under the root, pass `--root <path-to-your-project>` in `args` (or use `${workspaceFolder}` in Cursor and VS Code).
- **`invalid choice: 'mcp'`:** an unpinned `uvx truequery` or `pip install truequery` skips pre-releases and installs `0.2.0`, which predates `mcp`. Pin the pre-release version (`truequery==0.3.0b1` or later).
- **Local Parquet/CSV verification says the data reader isn't installed:** install DuckDB (`pip install "truequery[data]==0.3.0b1"`, or with `uvx`, add `--with "duckdb>=1.2.0"`). SQLite needs no extra.
