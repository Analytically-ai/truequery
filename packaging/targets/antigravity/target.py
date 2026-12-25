"""Antigravity: packages/antigravity/, a native Antigravity plugin.

Layout (SOURCES.md): `plugin.json` at the package root, the skill in
`skills/truequery/`, the MCP server in `mcp_config.json`, and
`bin/truequery` (+ `bin/truequery.cmd`, `.gitattributes`) for the skill's
fallback launcher. Everything runs the published engine:
`uvx --from truequery==<version>`.

Antigravity MCP servers inherit the agent's environment directly and
`mcp_config.json` does not expand `${env:VAR}` placeholders (verified
with `agy plugin validate --strict` on `agy` 1.6.4), so no `env` map is
written.

No `hooks.json` yet. Antigravity supports native plugin hooks at the
plugin root (`hooks.json`, with camelCase protojson payloads for
`SessionStart`, `PostToolUse` and `Stop`), but the engine has no
`antigravity` harness yet (`truequery hook --harness` takes claude,
codex or muse). Left for the lead to assign a harness in `hook.py`.
"""

from __future__ import annotations

from pathlib import Path

import truequery_packaging as pk

OUTPUT = "packages/antigravity"
MANAGES = "tree"


def plugin_json(source: pk.Source) -> dict:
    m = source.manifest
    return {
        "name": m["name"],
        "version": source.version,
        "description": m["description"],
        "author": {"name": m["author"]["name"], "url": m["author"]["url"]},
        "homepage": m["homepage"],
        "repository": m["repository"],
        "license": m["license"],
        "keywords": list(m["keywords"]),
    }


def mcp_config_json(source: pk.Source) -> dict:
    name, entry = source.mcp_server()
    # Antigravity inherits the agent's environment and does not expand
    # ${env:VAR} in mcp_config.json, so env names from mcp.yaml are left
    # out rather than written as literal placeholders.
    server = {
        "command": entry["command"],
        "args": list(entry["args"]),
    }
    return {"mcpServers": {name: server}}


def build(source: pk.Source, out_dir: Path) -> list[Path]:
    agent = source.hook_agent("antigravity")
    if agent and agent.get("harness"):
        raise pk.BuildError("hooks.yaml gives antigravity a harness, but this "
                            "target doesn't write hooks yet")
    written = [
        pk.write_json(out_dir, "plugin.json", plugin_json(source)),
        pk.write_json(out_dir, "mcp_config.json", mcp_config_json(source)),
    ]
    written += pk.copy_skill(source, out_dir)
    written += pk.write_launchers(source, out_dir, "Antigravity")
    return written


def validate(out_dir: Path) -> pk.Result:
    return pk.run_validator(["agy", "plugin", "validate", str(out_dir),
                             "--strict"])
