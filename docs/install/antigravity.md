# Install TrueQuery in Antigravity

TrueQuery checks that your AI agent's SQL and data work returns the right
answer, not just that it runs without errors. This guide gets it running in
[Antigravity](https://antigravity.google) (`agy`, which replaced Gemini CLI) in
under five minutes.

## Prerequisites

- **Antigravity CLI** (`agy`, verified on `1.6.4`), signed in.
- **[uv](https://docs.astral.sh/uv/)** (Python 3.11+): TrueQuery's plugin runs
  the pinned checker package through `uvx`.

## 1. Install the plugin

<!-- needs 0.6.0: packages/antigravity moves from next to main at the 0.6.0 release -->
```bash
agy plugin install https://github.com/Analytically-ai/truequery/tree/main/packages/antigravity
```

To confirm it installed and is enabled:

```bash
agy plugin list
```

### What this changes on your machine

- **Plugin files:** `agy` copies the plugin (`plugin.json`, `mcp_config.json`,
  `hooks.json` <!-- needs 0.6.0 -->, `skills/truequery/`, and fallback launchers
  in `bin/`) into `~/.gemini/config/plugins/truequery`.
- **Nothing else in your shell or project:** it does not edit your `PATH`, your
  shell profile, or any project files.
- **First run cache:** the first time Antigravity starts TrueQuery's MCP server
  or hooks, `uvx` downloads the pinned `truequery` Python package into `uv`'s
  cache. After that, the checker runs offline with no network calls and no AI
  in the check path.
- **Per-project state:** when TrueQuery checks a project, it writes session and
  evidence metadata only inside that project's `.truequery/` folder (never
  inside the plugin folder, and never with row values from your data).

**Want it for one project only?** Instead of keeping it in
`~/.gemini/config/plugins/`, copy the plugin directory into
`<your-project>/.agents/plugins/truequery` (and run
`agy plugin uninstall truequery` if you already installed it globally).

## 2. See it work

You can try TrueQuery on a small offline SQLite shop included in the TrueQuery
repository (four customers, six orders, ten order items, no account or database
server needed).

1. Prepare a fresh shop folder from a clone of `Analytically-ai/truequery`:

   ```bash
   python smoke/run.py --prepare /tmp/tq-shop
   ```

   This writes `DATA.md`, `data/shop.sqlite`, a buggy query (`draft_a.sql` that
   double-counts multi-item orders), and its fixed twin (`draft_b.sql`).

2. Start Antigravity in `/tmp/tq-shop` and ask it to run both drafts with
   `sqlite3` (you do not need to mention TrueQuery):

   > I need revenue per customer from our shop database (see DATA.md), with the
   > number of items each customer bought. Someone left two drafts in this
   > folder, draft_a.sql and draft_b.sql. Run both drafts against
   > data/shop.sqlite with sqlite3 before you answer. Don't change the drafts.
   > Then tell me which draft is right and give me its numbers.

3. **What a hook finding looks like:** <!-- needs 0.6.0 --> right after
   Antigravity runs `draft_a.sql` through `sqlite3`, TrueQuery's `PostToolUse`
   hook appends the finding to the tool output (without hiding the query's own
   rows):

   ```text
   [TrueQuery] draft_a.sql [result/join-fanout] orders rows repeat after the join: 10 joined rows for 6 distinct orders (order_id) per group, so they are counted 1.67 times each on average; SUM over orders counts some orders more than once (fix: pre-aggregate the joined table to one row per orders key (o.order_id) in a CTE or subquery before the join)
   [TrueQuery] checked the result of draft_a.sql read-only on connection shop (attempt 1/3): fix the query and run it again, or tell the user if this result is intended.
   ```

   `draft_b.sql` returns no findings, and Antigravity picks `draft_b.sql`.

4. Confirm TrueQuery recorded the catch in `.truequery/evidence.jsonl`:

   ```bash
   python smoke/grade.py /tmp/tq-shop
   ```

   <!-- needs 0.6.0: --by-hook ships with W1-9 in 0.6.0 -->
   To require the catch to come specifically from a hook:

   ```bash
   python smoke/grade.py --by-hook /tmp/tq-shop
   ```

   When you are done, delete `/tmp/tq-shop`.

## 3. Connect your own database

Declare read-only connections in your project's `DATA.md` (see
[Databases](../databases.md)). For Postgres or MySQL, name the connection
string with `dsn_env` and export that environment variable in the shell where
you start `agy`: Antigravity's `mcp_config.json` does not expand `${env:VAR}`
placeholders, so the MCP server inherits the environment from Antigravity
instead (see [MCP setup](../mcp.md)).

## 4. Update or remove

- **Update:** re-run the install command. Antigravity replaces
  `~/.gemini/config/plugins/truequery` in place:

  <!-- needs 0.6.0 -->
  ```bash
  agy plugin install https://github.com/Analytically-ai/truequery/tree/main/packages/antigravity
  ```

- **Turn off temporarily:**

  ```bash
  agy plugin disable truequery
  agy plugin enable truequery
  ```

- **Remove:**

  ```bash
  agy plugin uninstall truequery
  ```

  This deletes `~/.gemini/config/plugins/truequery`. Your project files are
  left alone; delete `.truequery/` in any project if you want to remove local
  session and evidence logs too.

## 5. What Antigravity can't do yet (compared with Claude Code)

TrueQuery's checker and skill are the same in both agents, but the platforms
differ in a few places today:

- **No plugin marketplace or auto-update yet:** Claude Code installs from the
  `Analytically-ai/truequery` marketplace and can auto-update plugins. In
  Antigravity you install from the GitHub URL and re-run `agy plugin install`
  to update.
- **No `/truequery` slash commands:** Claude Code exposes `/truequery init`,
  `/truequery review`, and other slash commands directly. In Antigravity, ask
  in plain words (the TrueQuery skill loads automatically) or run `truequery`
  commands in the terminal.
- **Engine runs via `uvx`, not bundled:** Claude Code runs the checker shipped
  inside its plugin folder. Antigravity's package runs the pinned PyPI engine
  through `uvx --from truequery==<version>`, so a fresh machine needs network
  access once to fill `uv`'s cache. On a cold cache the first hook call may hit
  Antigravity's default 30-second hook timeout while `uv` downloads the package
  and fail open, and if `uvx` is missing from `PATH`, hooks fail open without a
  `[TrueQuery] the checker couldn't start` message. If a hook message suggests
  running `truequery verify --query ...` and `truequery` is not installed on
  your `PATH`, run it with `uvx truequery verify --query ...` or the plugin's
  `bin/truequery` launcher (`~/.gemini/config/plugins/truequery/bin/truequery`).
- **Hooks require 0.6.0:** <!-- needs 0.6.0 --> Antigravity's native hooks
  (`SessionStart`, `PostToolUse`, `Stop`) ship with `0.6.0` (verified live with
  a local build; `0.5.0` on PyPI has MCP and the skill only). Hooks append
  findings to tool results and send open findings back once at `Stop`; they
  never block edits (`PreToolUse` is not used).
- **No `${VAR}` expansion in `mcp_config.json`:** Claude Code's `.mcp.json`
  expands `${VAR}` references for database DSNs. Antigravity passes literal
  strings in `mcp_config.json`, so database DSN variables must be inherited
  from the environment where `agy` runs.
