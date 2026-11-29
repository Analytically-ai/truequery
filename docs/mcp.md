# TrueQuery MCP server

This needs `truequery` `0.3.0b1` or later (a pre-release, so pin the version when installing with `pip` or `uvx`).

`truequery mcp` runs a local, read-only Model Context Protocol (MCP) server over stdio. It exposes the same deterministic engine as the TrueQuery CLI to any agent that speaks MCP, with zero extra dependencies beyond the core package (`sqlglot` and `pyyaml`).

If you already use the TrueQuery plugin in Claude Code or Muse Code, you do not need MCP as well — the plugin already runs the same CLI and hooks directly.

## What the tools do

Every tool runs the same code as its CLI command and returns the same plain-text output, with the status in plain words on the first line. The first line says `findings reported` for any finding (warnings and advisories too), `nothing checked` when no SQL or Python file was read, and `nothing verified` when no data was read. Findings are returned as normal tool output (`isError: false`); `isError: true` is reserved for invalid arguments, paths outside the project root, or unexpected crashes. Responses are capped at about 50,000 characters: the first line and the receipt (which says what wasn't checked) are kept whole, findings are cut from the middle, and a note says how many were left out and which argument narrows the call.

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

The `uvx --from truequery==…` form downloads TrueQuery from PyPI the first time the client starts it (then `uv` uses its cache). The server itself makes no network calls. The `pip` form uses the copy you installed.

### Claude Code — Early access

Docs: <https://code.claude.com/docs/en/mcp> (checked 2026-11-28)

For Claude Code users without the TrueQuery plugin, add the server from the CLI. This adds it to local scope (you only, in this project, stored in `~/.claude.json`); add `--scope project` to write the project's `.mcp.json` instead, or `--scope user` for all your projects:

```sh
claude mcp add --transport stdio truequery -- uvx --from truequery==0.3.0b1 truequery mcp
```

Or with a `pip`-installed `truequery`:

```sh
claude mcp add --transport stdio truequery -- truequery mcp
```

Or paste into the project's `.mcp.json` (shared with your team):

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

Claude Code sets `CLAUDE_PROJECT_DIR` for the servers it starts, and `truequery mcp` uses it as the root when `--root` isn't given.

### Cursor — Early access

Docs: <https://cursor.com/docs/mcp> (checked 2026-11-28)

Paste into the project file `.cursor/mcp.json` (`${workspaceFolder}` is the project folder):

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

For the user file `~/.cursor/mcp.json`, leave out `--root` and `${workspaceFolder}`: the server then uses the folder Cursor starts it in (pass `--root <dir>` if that's the wrong folder). `--print-config cursor` prints both blocks.

### VS Code (GitHub Copilot) — Early access

Docs: <https://code.visualstudio.com/docs/agents/reference/mcp-configuration> (checked 2026-11-28)

Paste into your personal file `~/.copilot/mcp-config.json` (or `$COPILOT_HOME/mcp-config.json`), or for a team into `.mcp.json` at the workspace root (VS Code offers that file when the experimental setting `chat.mcp.workspaceRootConfig.enabled` is on). Both use top-level `mcpServers`. The server uses the folder Copilot starts it in; pass `--root <dir>` if needed:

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
        "mcp"
      ]
    }
  }
}
```

With `pip`-installed `truequery`, set `"command": "truequery"` and `"args": ["mcp"]`.

Older VS Code setups use `.vscode/mcp.json` or the profile's `mcp.json` (`MCP: Open User Configuration`), with top-level `servers` and `"args": [..., "mcp", "--root", "${workspaceFolder}"]`. VS Code calls that format deprecated and says it will be removed in February 2027. `--print-config vscode` prints both.

### Codex — Early access

Docs: <https://learn.chatgpt.com/docs/extend/mcp> (checked 2026-11-28)

Paste into project `.codex/config.toml` (trusted projects) or user `~/.codex/config.toml` (or run `codex mcp add truequery -- uvx --from truequery==0.3.0b1 truequery mcp`). Uses the folder Codex starts the server in; pass `--root <dir>` if needed:

```toml
[mcp_servers.truequery]
command = "uvx"
args = ["--from", "truequery==0.3.0b1", "truequery", "mcp"]
```

With `pip`-installed `truequery`, set `command = "truequery"` and `args = ["mcp"]`.

### Antigravity (IDE and CLI) — Early access

Docs: <https://antigravity.google/docs/mcp> (checked 2026-11-28)

Antigravity (CLI: `agy`) replaced Gemini CLI; `truequery mcp --print-config gemini` works as an alias for `antigravity`. Paste into workspace `.agents/mcp_config.json` or global `~/.gemini/config/mcp_config.json`. Uses the folder Antigravity starts the server in; pass `--root <dir>` if needed:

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

### Other clients

Windsurf isn't listed for beta.1: its documentation now redirects to Devin's, and no current official page confirms its config file (checked 2026-11-28). Any client that starts a stdio server with a command and arguments can run `uvx --from truequery==0.3.0b1 truequery mcp --root <project>`.

## The project root and what can be written

- `truequery mcp [--root DIR]` defaults to `CLAUDE_PROJECT_DIR` when that is set (Claude Code sets it), else the working directory the client starts the server in.
- Every path argument is resolved with `os.path.realpath` and verified with `os.path.commonpath` to stay inside the root, including symlinks. Paths starting with `-`, paths with a control character (such as a newline), and paths escaping the root are refused.
- Nothing else outside the root is read either. When a file's real path is outside the root, it is skipped and listed under `Not checked` (`outside the project root`). This covers:
  - code files found by walking a folder, and dbt schema YAML (including the `.yml` files next to a model that can set its `unique_key`);
  - `dbt_project.yml`, `profiles.yml` and SQLMesh config files in the root, used to detect the stack and dialect;
  - `.truequery/ignores.json`, when it or the `.truequery` folder links out of the root: no ignores are used, so a finding is never hidden by a file from outside;
  - `DATA.md`, `contracts/*.yaml` and `metrics/*.yaml` that are links out of the root (or inside a `contracts/` or `metrics/` folder that is one);
  - the lookups for contracts, metrics and `DATA.md` in parent folders: they stop at the root.
- Three things outside the root are read on purpose, as on the CLI:
  - your user settings (`~/.config/truequery/config.yaml`);
  - in a dbt project without its own `profiles.yml`, `~/.dbt/profiles.yml` (TrueQuery uses only its adapter type, to pick the SQL dialect);
  - data under a base declared in `DATA.md` (`bases:`) that points outside the root (an absolute path, or the folder its environment variable names): `truequery_verify` and `truequery_review` (`data: true`) read the data files there, because that is where the project says its data lives. Only read, never written.
- If the root contains no project files (`DATA.md`, `contracts/`, `dbt_project.yml`, `.sql`, or `.py`), the tool says so and explains how to pass `--root`.

Files a tool can write (verified from the code):

- `truequery_context`, `truequery_detect`, `truequery_rules`, and `truequery_review` (with `data: false`): **writes nothing**.
- `truequery_verify` and `truequery_review` (with `data: true`): writes **only** TrueQuery's own audit log under `<root>/.truequery/`:
  - `<root>/.truequery/.gitignore` (created or updated to ignore `evidence.jsonl` and `evidence.jsonl.1`);
  - `<root>/.truequery/evidence.jsonl` (appended with this run's verification records);
  - `<root>/.truequery/evidence.jsonl.1` (created when `evidence.jsonl` rotates past 5 MB).

No MCP tool ever writes to `DATA.md`, `contracts/`, `metrics/`, `.truequery/ignores.json`, or your code.

## What it never does

- **No network calls.** The server communicates only over stdin/stdout and never imports remote database drivers or opens sockets. (The `uvx` launcher downloads the package once; see Setup.)
- **No remote database connections.** `truequery_verify` and `truequery_review` (`data: true`) read only local files and local SQLite/DuckDB databases declared in `contracts/*.yaml`.
- **No model calls.** Every check is deterministic Python (`sqlglot` and `ast`).

## Protocol versions

Transport: stdio, newline-delimited JSON-RPC 2.0, UTF-8, LF-only (`\n`, never `\r\n`). Frames are written as ASCII JSON (other characters as `\u` escapes). The frame stream is a private copy of the real stdout; file descriptor 1 and `sys.stdout` point at stderr while the server runs, so neither a stray `print` nor a C library (DuckDB's progress bar, which TrueQuery also switches off) can reach it.

Supported MCP protocol versions (spec checked 2026-11-28 at <https://modelcontextprotocol.io/specification/2026-07-28>):

- **Stateless (`2026-07-28`):** `server/discover`, and per-request `params._meta["io.modelcontextprotocol/protocolVersion"]` without an `initialize` handshake. Results for that version carry `resultType: "complete"`; `server/discover` and `tools/list` also carry `ttlMs: 0` and `cacheScope: "private"` (always re-fetch). An unsupported `_meta` version gets JSON-RPC error `-32022` with `data.supported` and `data.requested`.
- **Handshake (`2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`):** echoes any supported version requested in `initialize`, or answers with `2025-11-25` when the client requests another one.
- **Feature gating:** tool `annotations` (`readOnlyHint: true`, `openWorldHint: false`, `idempotentHint: true`) are included on `2025-03-26` and later, and omitted on `2024-11-05`.
- **Capabilities advertised:** `{"tools": {}}` only (no resources, prompts, or sampling).
- **Errors:** a request before `initialize` (without a 2026-07-28 `_meta`) gets `-32600`; an `id` of `null` gets `-32600` (MCP doesn't allow it); invalid JSON, including JSON nested too deeply, gets `-32700`; a batch gets `-32600`; an unexpected failure while handling a request gets `-32603`, and the server keeps running.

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
- **Wrong project root:** if a tool reports no project files under the root, pass `--root <path-to-your-project>` in `args` (or use `${workspaceFolder}` in Cursor's project file; Claude Code passes `CLAUDE_PROJECT_DIR`).
- **`invalid choice: 'mcp'`:** an unpinned `uvx truequery` or `pip install truequery` skips pre-releases and installs `0.2.0`, which predates `mcp`. Pin the pre-release version (`truequery==0.3.0b1` or later).
- **Local Parquet/CSV verification says the data reader isn't installed:** install DuckDB (`pip install "truequery[data]==0.3.0b1"`, or with `uvx`, add `--with "duckdb>=1.2.0"`). SQLite needs no extra.
