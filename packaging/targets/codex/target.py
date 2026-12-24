"""Codex: packages/codex/, a plugin in Codex's compatibility layout.

Layout (SOURCES.md): `.codex-plugin/plugin.json`, the skill in
`skills/truequery/`, the MCP server in `.mcp.json`, hooks in
`hooks/hooks.json`, and `bin/truequery` for the skill's fallback. The
compatibility layout, not the portable Agent Plugins one, because the
docs give hooks and `env_vars` (forwarding a variable by name, never a
value) only there, and Codex's own scaffold still writes it.

Everything runs the published engine: `uvx --from truequery==<version>`.
The hooks call `truequery hook --harness codex` (the engine's Codex
harness reads `apply_patch`'s patch text and answers a Stop with
`decision: block`).

Not here: the marketplace file Codex reads (`.agents/plugins/marketplace.json`
at the repo root, outside W1-2's folders) and an icon (`interface.logo`,
`composerIcon`, which the docs call required for Codex packages). Both are
left for W1-3, which installs the package live.
"""

from __future__ import annotations

from pathlib import Path

import truequery_packaging as pk

OUTPUT = "packages/codex"
MANAGES = "tree"
CATEGORY = "Developer Tools"


# Codex shows `interface.shortDescription` as the subtitle beside the
# name: "required, at most 30 characters" (SOURCES.md, submission docs).
SHORT_MAX = 30


def plugin_json(source: pk.Source) -> dict:
    m = source.manifest
    if len(m["short_description"]) > SHORT_MAX:
        raise pk.BuildError(f"manifest.yaml: short_description is "
                            f"{len(m['short_description'])} characters; "
                            f"Codex allows {SHORT_MAX}")
    return {
        "name": m["name"],
        "version": source.version,
        "description": m["description"],
        "author": {"name": m["author"]["name"], "url": m["author"]["url"]},
        "homepage": m["homepage"],
        "repository": m["repository"],
        "license": m["license"],
        "keywords": list(m["keywords"]),
        "skills": "./skills/",
        "mcpServers": "./.mcp.json",
        "hooks": "./hooks/hooks.json",
        "interface": {
            "displayName": m["display_name"],
            "shortDescription": m["short_description"],
            "longDescription": m["description"],
            "developerName": m["author"]["name"],
            "category": CATEGORY,
            "capabilities": [],
            "websiteURL": m["homepage"],
        },
    }


def mcp_json(source: pk.Source) -> dict:
    name, entry = source.mcp_server()
    server = {"command": entry["command"], "args": list(entry["args"])}
    names = [env["name"] for env in entry.get("env") or []]
    if names:
        server["env_vars"] = names   # forwarded by name; never a value
    return {"mcpServers": {name: server}}


def hooks_json(source: pk.Source) -> dict:
    agent = source.hook_agent("codex")
    if agent is None or not agent.get("harness"):
        raise pk.BuildError("hooks.yaml: codex needs an entry with harness")
    command = " ".join(source.hook_command(agent["harness"]))
    handler = [{"type": "command", "command": command}]
    matcher = "|".join(f"^{tool}$" for tool in agent["after_edit_tools"])
    out = {}
    for moment in ("session_start", "after_edit", "end_of_turn"):
        group = {"hooks": handler}
        if moment == "after_edit":
            group = {"matcher": matcher, "hooks": handler}
        out[agent["events"][moment]] = [group]
    return {"hooks": out}


def build(source: pk.Source, out_dir: Path) -> list[Path]:
    written = [
        pk.write_json(out_dir, Path(".codex-plugin") / "plugin.json",
                      plugin_json(source)),
        pk.write_json(out_dir, ".mcp.json", mcp_json(source)),
        pk.write_json(out_dir, Path("hooks") / "hooks.json",
                      hooks_json(source)),
    ]
    written += pk.copy_skill(source, out_dir)
    written += pk.write_launchers(source, out_dir, "Codex")
    return written


def validate(out_dir: Path) -> pk.Result:
    # Codex documents no plugin validator (`codex plugin` has add, list,
    # marketplace and remove: SOURCES.md). Installing is W1-3's test.
    return pk.Result("skipped", "skipped: Codex has no plugin validator "
                     "(its docs, read 2026-12-24); W1-3 installs it live")
