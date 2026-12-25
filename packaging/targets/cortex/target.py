"""Cortex Code: packages/cortex/, a plugin in Cortex Code's own layout.

Layout (SOURCES.md): `.cortex-plugin/plugin.json`, the skill in
`skills/truequery/` and the MCP server in `.mcp.json` (both picked up by
default), and `bin/truequery` for the skill's fallback. The MCP server
runs the published engine: `uvx --from truequery==<version>`.

No hooks yet. Cortex Code has hooks (PostToolUse on `edit`, `write`,
`bash`; Stop), but the engine has no Cortex harness, and its Stop can't
send a turn back as far as the CLI docs say. W1-5 adds the harness and
the hooks; hooks.yaml already records Cortex's event and tool names.

Open for W1-5: the CLI docs show `cortex plugin install owner/repo` with
the manifest at the repository root and document no sub-folder install
(only the Desktop app takes `owner/repo/<path>`).
"""

from __future__ import annotations

from pathlib import Path

import truequery_packaging as pk

OUTPUT = "packages/cortex"
MANAGES = "tree"


def plugin_json(source: pk.Source) -> dict:
    m = source.manifest
    return {
        "name": m["name"],
        "description": m["description"],
        "version": source.version,
        "author": {"name": m["author"]["name"], "url": m["author"]["url"]},
    }


def mcp_json(source: pk.Source) -> dict:
    name, entry = source.mcp_server()
    server = {"type": "stdio", "command": entry["command"],
              "args": list(entry["args"])}
    names = [env["name"] for env in entry.get("env") or []]
    if names:
        # Cortex expands ${VAR} from the user's environment; a value is
        # never written.
        server["env"] = {n: "${" + n + "}" for n in names}
    return {"mcpServers": {name: server}}


def build(source: pk.Source, out_dir: Path) -> list[Path]:
    agent = source.hook_agent("cortex")
    if agent and agent.get("harness"):
        raise pk.BuildError("hooks.yaml gives cortex a harness, but this "
                            "target doesn't write hooks yet (W1-5)")
    written = [
        pk.write_json(out_dir, Path(".cortex-plugin") / "plugin.json",
                      plugin_json(source)),
        pk.write_json(out_dir, ".mcp.json", mcp_json(source)),
    ]
    written += pk.copy_skill(source, out_dir)
    written += pk.write_launchers(source, out_dir, "Cortex Code")
    return written


def validate(out_dir: Path) -> pk.Result:
    return pk.run_validator(["cortex", "plugin", "validate", str(out_dir)])
