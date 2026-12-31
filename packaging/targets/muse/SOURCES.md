# Muse Code: sources for the plugin format

| What | Source | Read |
|---|---|---|
| Public plugin docs | Not found: a web search for Muse Code's plugin docs found none | 2026-12-24 |
| Commands: `muse plugins validate <path> [--json]`, `marketplace add <name> <source>`, `install <plugin>@<marketplace>`, `approve` | `muse plugins --help` (Muse Code 1.5.5) | 2026-12-24 |
| How Muse reads `plugin/`: `manifest_family: "claude-compatible"`; skills, hooks (SessionStart, PostToolUse, Stop) "supported"; `author`, `homepage`, `repository`, `license`, `keywords` are "presentation-only and not imported" (warnings) | `muse plugins validate ./plugin --json` (Muse Code 1.5.5) | 2026-12-24 |
| Muse's tool names (`edit_file`, `write_file`, `multi_edit`, `apply_patch`, `bash`) | The engine's `hook.py` (`MUSE_TOOLS`, `HARNESSES["muse"]`), tested live in Muse 1.4.14 (STATE.md, 0.1.4) | 2026-12-24 |

Muse reads the Claude Code plugin as it is, so the `muse` target writes the
`claude` target's files. The format has no place we need that it lacks.
Muse's validator exits 0 with five warnings (the presentation-only fields
above); the target fails only on an error diagnostic.
