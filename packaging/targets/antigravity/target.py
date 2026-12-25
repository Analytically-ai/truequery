"""Antigravity: packages/antigravity/, a native Antigravity plugin.

Layout (SOURCES.md): `plugin.json` at the package root, the skill in
`skills/truequery/`, the MCP server in `mcp_config.json`, native hooks in
`hooks.json`, and `bin/truequery` (+ `bin/truequery.cmd`, `.gitattributes`)
for the skill's fallback launcher. Everything runs the published engine:
`uvx --from truequery==<version>`.

Antigravity MCP servers inherit the agent's environment directly and
`mcp_config.json` does not expand `${env:VAR}` placeholders (verified
with `agy plugin validate --strict` on `agy` 1.6.4), so no `env` map is
written.

Native hooks (`hooks.json`) invoke `truequery hook --harness antigravity` on
`SessionStart`, `PostToolUse` (file edits and `run_command`), and `Stop`,
reading and writing Antigravity's strict camelCase protojson contract.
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
        "displayName": m["display_name"],
        "version": source.version,
        "description": m["description"],
        "author": {"name": m["author"]["name"], "url": m["author"]["url"]},
        "homepage": m["homepage"],
        "repository": m["repository"],
        "license": m["license"],
        "keywords": list(m["keywords"]),
    }


def hooks_json(source: pk.Source) -> dict:
    agent = source.hook_agent("antigravity")
    if agent is None or not agent.get("harness"):
        raise pk.BuildError("hooks.yaml: antigravity needs an entry with harness")
    command = " ".join(source.hook_command(agent["harness"]))
    handler = {"type": "command", "command": command}
    matcher = "|".join(f"^{tool}$" for tool in agent["after_edit_tools"])
    events = agent["events"]
    return {
        "truequery": {
            events["session_start"]: [dict(handler)],
            events["after_edit"]: [
                {"matcher": matcher, "hooks": [dict(handler)]},
            ],
            events["end_of_turn"]: [dict(handler)],
        }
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
    written = [
        pk.write_json(out_dir, "plugin.json", plugin_json(source)),
        pk.write_json(out_dir, "mcp_config.json", mcp_config_json(source)),
        pk.write_json(out_dir, "hooks.json", hooks_json(source)),
    ]
    written += pk.copy_skill(source, out_dir)
    written += pk.write_launchers(source, out_dir, "Antigravity")
    return written


def validate(out_dir: Path) -> pk.Result:
    return pk.run_validator(["agy", "plugin", "validate", str(out_dir),
                             "--strict"])
