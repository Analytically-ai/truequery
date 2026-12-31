"""Claude Code: the plugin in plugin/, which the marketplace installs.

Writes plugin/.claude-plugin/plugin.json and plugin/hooks/hooks.json from
the source, and checks that .claude-plugin/marketplace.json lists the
plugin at ./plugin. Everything else in plugin/ (the skill, the engine, the
launcher in bin/, the hook shim in scripts/) stays as it is: Claude Code
runs the plugin's own engine. The Muse Code target writes the same two
files, byte for byte (Muse reads this plugin as a Claude-format bundle).

The two files keep the key order they were released with, so a build of
an unchanged source leaves plugin/ byte for byte as it was.

No MCP server in plugin.json: the plugin has never shipped one (Claude
Code users add `truequery mcp` themselves, docs/mcp.md), and adding it
would change what an installed plugin starts.
"""

from __future__ import annotations

import json
from pathlib import Path

import truequery_packaging as pk

OUTPUT = "plugin"
MANAGES = "files"
MARKETPLACE = Path(".claude-plugin") / "marketplace.json"


def plugin_json(source: pk.Source) -> dict:
    m = source.manifest
    return {
        "name": m["name"],
        "version": source.version,
        "description": m["description"],
        "author": {"name": m["author"]["name"]},
        "homepage": m["homepage"],
        "repository": m["repository"],
        "license": m["license"],
        "keywords": list(m["keywords"]),
    }


def hooks_json(source: pk.Source) -> dict:
    """One hooks file for every agent that reads plugin/."""
    plugin = source.hooks["plugin"]
    events = None
    for agent in plugin["agents"]:
        entry = source.hook_agent(agent)
        if entry is None:
            raise pk.BuildError(f"hooks.yaml: plugin agent {agent} has no "
                                "agents entry")
        if events is not None and entry["events"] != events:
            raise pk.BuildError("hooks.yaml: the agents that share plugin/ "
                                "must use the same event names")
        events = entry["events"]
    handler = [{"type": "command", "command": plugin["command"]}]
    out = {}
    for moment in ("session_start", "after_edit", "end_of_turn"):
        group = {"hooks": handler}
        if moment == "after_edit":
            group = {"matcher": plugin["after_edit_matcher"].strip(),
                     "hooks": handler}
        out[events[moment]] = [group]
    return {"hooks": out}


def _check_marketplace(source: pk.Source) -> None:
    path = source.root / MARKETPLACE
    try:
        market = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise pk.BuildError(f"{MARKETPLACE}: {exc}") from None
    entries = [p for p in market.get("plugins", [])
               if p.get("name") == source.name]
    if [p.get("source") for p in entries] != ["./plugin"]:
        raise pk.BuildError(f"{MARKETPLACE} must list {source.name} once, "
                            "with source ./plugin")


def build(source: pk.Source, out_dir: Path) -> list[Path]:
    _check_marketplace(source)
    return [
        pk.write_json(out_dir, Path(".claude-plugin") / "plugin.json",
                      plugin_json(source), sort_keys=False),
        pk.write_json(out_dir, Path("hooks") / "hooks.json",
                      hooks_json(source), sort_keys=False),
    ]


def validate(out_dir: Path) -> pk.Result:
    return pk.run_validator(["claude", "plugin", "validate", str(out_dir)])
