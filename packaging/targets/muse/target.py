"""Muse Code: the same plugin/ as Claude Code.

Muse installs from the same marketplace (./plugin) and reads the plugin
as a Claude-format bundle (`muse plugins validate` calls it
"claude-compatible"). So this target writes the Claude target's two
files, with the same bytes: the build stops if they ever differ. What is
Muse's own here is its tool names in hooks.yaml (the plugin's matcher
must cover them) and its validator.
"""

from __future__ import annotations

from pathlib import Path

import truequery_packaging as pk

OUTPUT = "plugin"
MANAGES = "files"


def build(source: pk.Source, out_dir: Path) -> list[Path]:
    if "muse" not in source.hooks["plugin"]["agents"]:
        raise pk.BuildError("hooks.yaml: muse reads plugin/, so it must be "
                            "one of plugin.agents")
    claude = pk.load_target(source.root, "claude").module
    return claude.build(source, out_dir)


def validate(out_dir: Path) -> pk.Result:
    # Muse exits 0 with warnings (fields it doesn't import, such as
    # `homepage`); an "error" diagnostic or an invalid bundle fails.
    def fails_on(output: str) -> str | None:
        if "severity=error" in output:
            return "error diagnostics"
        if not any(line.startswith("valid\t") for line in output.splitlines()):
            return "no 'valid' line"
        return None
    return pk.run_validator(["muse", "plugins", "validate", str(out_dir)],
                            fails_on=fails_on)
