# Package targets: the interface

One folder per agent: `packaging/targets/<name>/`. `python
tools/build_packages.py` loads each one's `target.py` and builds that
agent's package from the one source (`packaging/source/` and the skill in
`plugin/skills/truequery/`). This interface was fixed by W1-2's first
commit; change it only through the lead.

## What a target folder holds

- `target.py`: the four names below.
- Its templates, if any, beside it (read them with
  `Path(__file__).parent / "<file>"`).
- `SOURCES.md`: the agent's official docs the format comes from, each with
  its URL and the date it was read. Never write a format from memory; where
  the docs are silent, say so there.

## `target.py`

```python
import truequery_packaging as pk   # packaging/build.py

OUTPUT = "packages/<name>"   # folder, relative to the repo root
MANAGES = "tree"             # "tree" or "files"

def build(source: pk.Source, out_dir: Path) -> list[Path]: ...
def validate(out_dir: Path) -> pk.Result: ...
```

- **Import the helpers as `truequery_packaging`, never `packaging`.** The
  folder's name shadows the PyPI library `packaging`, which pip and
  setuptools use, so `tools/build_packages.py` loads `packaging/build.py`
  by path under that name before it loads any target.
- **`OUTPUT`**: where the package goes. `claude` and `muse` use `plugin`
  (both marketplaces install `./plugin`); every other agent uses
  `packages/<name>`.
- **`MANAGES`**:
  - `"tree"`: the folder is the target's alone. A build deletes it and
    writes it again, so nothing stale lingers, and `--check` compares the
    whole folder: a committed file the build no longer writes is a
    difference. Only allowed under `packages/`.
  - `"files"`: the folder holds hand-written files too (`plugin/` holds the
    engine, the shim and the launcher). Only the files `build()` returns are
    compared, and nothing else there is touched.
- **`build(source, out_dir)`** writes the package into `out_dir` and returns
  every path it wrote. `out_dir` is never assumed to be `<repo>/<OUTPUT>`:
  a `"tree"` target gets a fresh, empty folder beside its package (the
  build swaps it in only when `build()` succeeds, so a failed build leaves
  the committed package as it was), and `--check` builds under a temporary
  folder. So:
  - write only under `out_dir`, and only with the helpers below;
  - read the repo only through `source` (`source.root` for a file outside
    the source, such as `.claude-plugin/marketplace.json`), never by a path
    relative to the current folder;
  - no timestamps, no absolute paths, no machine-specific values in any
    file: the same source must give the same bytes on every machine;
  - raise `pk.BuildError("<what is wrong>")` when the source can't be
    built for this agent.

  Two targets may write the same file only with identical bytes (`claude`
  and `muse` both write `plugin/.claude-plugin/plugin.json` and
  `plugin/hooks/hooks.json`); the build stops otherwise.
- **`validate(out_dir)`** runs the agent's own validator on the built
  package, with `pk.run_validator([...])`. It returns
  `Result("skipped", "skipped: <validator> not installed")` when the
  validator isn't on PATH: a skip is never a pass. A validator that exits 0
  but only warns can be made to fail with `fails_on=`.

## What `source` gives a target (`pk.Source`)

| Field | What it is |
|---|---|
| `root` | The repository root |
| `version` | The engine version, from `plugin/engine/src/truequery/__init__.py` |
| `name` | `truequery` |
| `manifest` | `packaging/source/manifest.yaml`: `name`, `display_name`, `short_description`, `description`, `author` (`name`, `url`), `homepage`, `repository`, `license`, `keywords` |
| `mcp` | `packaging/source/mcp.yaml`, `{version}` filled in; `source.mcp_server()` gives `(name, entry)` with `command`, `args`, `description`, `env` (names only, never values) |
| `hooks` | `packaging/source/hooks.yaml`, `{version}` filled in: `moments` (`session_start`, `after_edit`, `end_of_turn`), `agents.<name>` (`harness`, `events` per moment, `after_edit_tools`), `plugin` (the shared `plugin/` hooks) |
| `hook_agent(name)` | That agent's `hooks.yaml` entry, or `None` |
| `hook_command(harness)` | `["uvx", "--from", "truequery==<version>", "truequery", "hook", "--harness", "<harness>"]` |
| `skill_dir`, `skill_files()` | The skill folder and its files, relative and sorted |

## Helpers (`truequery_packaging`)

| Helper | What it does |
|---|---|
| `write_text(out_dir, rel, text, executable=False)` | Writes UTF-8 with LF endings (CRLF for `.cmd`), mode 644 or 755; refuses absolute paths, `..` and writing through a link |
| `write_json(out_dir, rel, obj, sort_keys=True)` | 2-space indent, one final newline, keys sorted (pass `sort_keys=False` only to keep a released file's key order) |
| `json_text(obj, sort_keys=True)` | The same text, without writing |
| `copy_skill(source, out_dir, rel="skills/truequery")` | Copies the skill folder unchanged (a link in it is an error) |
| `write_launchers(source, out_dir, agent)` | `bin/truequery`, `bin/truequery.cmd` (run `uvx --from truequery==<version> truequery`) and a `.gitattributes` that pins their line endings |
| `run_validator(command, cwd=None, timeout=120, fails_on=None)` | Runs a validator if on PATH; returns a `Result` |
| `Result(status, detail, command=(), output="")` | `status` is `passed`, `failed` or `skipped` |
| `BuildError` | Raise it for a source this target can't build |
| `load_target(root, name)` | Another target (the `muse` target reuses `claude`'s build) |

## Packages that run the published engine

Every package outside `plugin/` runs the engine from PyPI, pinned to the
version it was built with: `uvx --from truequery==<version> truequery …`
(`source.mcp_server()` and `source.hook_command()`), never a path into
this repo. The skill's fallback ("run the plugin's own launcher,
`../../bin/truequery` from this skill's base directory") must work there
too: such a package ships `bin/truequery` (and `bin/truequery.cmd`) that
run that same `uvx` line (`pk.write_launchers`).

## The targets

| Target | Output | Owner |
|---|---|---|
| `claude` | `plugin/` (`.claude-plugin/plugin.json`, `hooks/hooks.json`) | B-install |
| `muse` | `plugin/` (the same two files) | B-install |
| `codex` | `packages/codex/` | B-install |
| `cortex` | `packages/cortex/` | B-install |
| `antigravity` | `packages/antigravity/` | the Antigravity session |
| `gemini` | `packages/gemini/` (later) | the Antigravity session |

`tools/build_packages.py` builds the plan's five (`claude`, `muse`,
`codex`, `cortex`, `antigravity`) and then any other target folder it
finds. A planned target without a `target.py` is listed as "target
missing", and `--check` fails on it.
