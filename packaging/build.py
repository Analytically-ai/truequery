"""One plugin source, built into each agent's package.

This file holds what every target shares: the `Source` (manifest, MCP
server, hooks, the skill folder and the version), the loader for
`packaging/targets/<name>/target.py`, deterministic write helpers, the
`Result` a validator returns, and the build and `--check` logic that
`tools/build_packages.py` runs. The interface is documented in
`packaging/targets/README.md`; change it only through the lead.

Import it as `truequery_packaging`, never as `packaging`: the folder name
shadows the PyPI library called `packaging`, which pip and setuptools
use. `tools/build_packages.py` and the tests load this file by path under
that name (see `load_self`), and targets do `import truequery_packaging`.
"""

from __future__ import annotations

import dataclasses
import filecmp
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Iterable

import yaml

MODULE_NAME = "truequery_packaging"

# Every package the plan names, in build order. A name here without a
# `packaging/targets/<name>/target.py` is reported as "target missing",
# and `--check` fails on it. Targets found on disk but not listed here
# are built after these, in name order.
EXPECTED_TARGETS = ("claude", "muse", "codex", "cortex", "antigravity")

# How a target's output folder is compared and refreshed:
#   "files": the target writes some files into a folder that holds other,
#            hand-written files too (plugin/). Only the files it returns
#            are compared, and nothing else there is ever removed.
#   "tree":  the folder is the target's alone (packages/<name>/). The
#            whole folder is compared, and a build replaces it, so a file
#            the build no longer writes doesn't linger.
MANAGES = ("files", "tree")

_VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"\s*$', re.MULTILINE)
# The version goes into shell commands (hooks, launchers), so it must be a
# plain PEP 440 release, pre-release, post- or dev-release: nothing else.
_PEP440 = re.compile(r"[0-9]+(\.[0-9]+)*((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?")
# A target name: a folder under packaging/targets/, nothing else.
_TARGET_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


class BuildError(Exception):
    """A build that can't go on: a bad source file or a bad target."""


# ---------------------------------------------------------------- source


@dataclasses.dataclass(frozen=True)
class Source:
    """Everything a target builds from. Read-only: never write into it."""

    root: Path           # the repository root
    version: str         # from plugin/engine/src/truequery/__init__.py
    manifest: dict       # packaging/source/manifest.yaml
    mcp: dict            # packaging/source/mcp.yaml, {version} filled in
    hooks: dict          # packaging/source/hooks.yaml, {version} filled in
    skill_dir: Path      # plugin/skills/truequery (tools/generate_skill.py)

    @property
    def name(self) -> str:
        return self.manifest["name"]

    def mcp_server(self) -> tuple[str, dict]:
        """(server name, its entry): the one MCP server TrueQuery ships."""
        servers = self.mcp["servers"]
        if len(servers) != 1:
            raise BuildError("mcp.yaml: expected exactly one server")
        (name, entry), = servers.items()
        return name, entry

    def hook_agent(self, agent: str) -> dict | None:
        """The hooks.yaml entry for one agent, or None when it has none."""
        return (self.hooks.get("agents") or {}).get(agent)

    def hook_command(self, harness: str) -> list[str]:
        """The hook command for a package that runs the published engine:
        `uvx --from truequery==<version> truequery hook --harness <name>`,
        as an argument list."""
        return [arg.replace("{harness}", harness)
                for arg in self.hooks["published_command"]]

    def skill_files(self) -> list[Path]:
        """Every file of the skill folder, relative to it, sorted. A link
        in it is an error: it could copy a file from outside the repo
        into every package."""
        files = []
        for p in self.skill_dir.rglob("*"):
            if p.is_symlink():
                raise BuildError(f"{p}: a link in the skill folder")
            if p.is_file() and not _ignored(p):
                files.append(p.relative_to(self.skill_dir))
        return sorted(files)


def _ignored(path: Path) -> bool:
    return (any(part == "__pycache__" for part in path.parts)
            or path.name in (".DS_Store",) or path.suffix == ".pyc")


def read_version(root: Path) -> str:
    init = root / "plugin" / "engine" / "src" / "truequery" / "__init__.py"
    found = _VERSION_RE.search(init.read_text(encoding="utf-8"))
    if not found:
        raise BuildError(f"{init}: no __version__ line")
    version = found.group(1)
    if not _PEP440.fullmatch(version):
        raise BuildError(f"{init}: __version__ {version!r} is not a plain "
                         "version such as 0.5.0 or 0.6.0b1")
    return version


def _fill(value, version: str):
    """`{version}` filled in every string of a YAML value."""
    if isinstance(value, str):
        return value.replace("{version}", version)
    if isinstance(value, list):
        return [_fill(v, version) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, version) for k, v in value.items()}
    return value


def _yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BuildError(f"{path}: {exc}") from None
    if not isinstance(data, dict):
        raise BuildError(f"{path}: expected a mapping at the top")
    return data


def load_source(root: Path | str) -> Source:
    root = Path(root).resolve()
    src = root / "packaging" / "source"
    version = read_version(root)
    manifest = _yaml(src / "manifest.yaml")
    if "version" in manifest:
        raise BuildError("manifest.yaml: no version here; it is read from "
                         "plugin/engine/src/truequery/__init__.py")
    for key in ("name", "display_name", "short_description", "description",
                "author", "homepage", "repository", "license", "keywords"):
        if key not in manifest:
            raise BuildError(f"manifest.yaml: missing {key}")
    mcp = _fill(_yaml(src / "mcp.yaml"), version)
    for name, entry in (mcp.get("servers") or {}).items():
        for env in entry.get("env", []) or []:
            if not isinstance(env, dict) or set(env) - {"name", "why"}:
                raise BuildError(f"mcp.yaml: {name}: an env entry is a "
                                 "name and a reason, never a value")
    hooks = _fill(_yaml(src / "hooks.yaml"), version)
    moments = hooks.get("moments") or {}
    for agent, entry in (hooks.get("agents") or {}).items():
        unknown = set(entry.get("events", {})) - set(moments)
        if unknown:
            raise BuildError(f"hooks.yaml: {agent}: unknown moment(s) "
                             f"{sorted(unknown)}")
    skill_dir = root / "plugin" / "skills" / manifest["name"]
    if not (skill_dir / "SKILL.md").is_file():
        raise BuildError(f"{skill_dir}/SKILL.md not found")
    return Source(root=root, version=version, manifest=manifest, mcp=mcp,
                  hooks=hooks, skill_dir=skill_dir)


# ---------------------------------------------------------------- writes


def json_text(obj, *, sort_keys: bool = True) -> str:
    """JSON as every package writes it: 2-space indent, UTF-8, one final
    newline. Keys sorted unless the target keeps a file's existing order
    (plugin/'s files, so they stay byte for byte what was released)."""
    return json.dumps(obj, indent=2, sort_keys=sort_keys,
                      ensure_ascii=False) + "\n"


def _safe_path(out_dir: Path, rel: str | Path) -> Path:
    """out_dir/rel, refusing a path that could land outside out_dir: an
    absolute path, `..`, or a link at out_dir or any folder under it."""
    rel = Path(rel)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise BuildError(f"{rel}: a package path is relative and has no ..")
    here = out_dir
    for part in (None, *rel.parts[:-1]):
        if part is not None:
            here = here / part
        if here.is_symlink():
            raise BuildError(f"{here}: a link; the build never writes "
                             "through one")
    return out_dir / rel


def write_text(out_dir: Path, rel: str | Path, text: str, *,
               executable: bool = False) -> Path:
    """Write one text file under out_dir. Line endings are LF, except a
    `.cmd` file gets CRLF (what `.gitattributes` checks it out with, and
    what cmd.exe needs). No timestamps, no machine paths: a target must
    never put either into `text`. Returns the path written."""
    path = _safe_path(out_dir, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = text.replace("\r\n", "\n")
    if path.suffix.lower() == ".cmd":
        text = text.replace("\n", "\r\n")
    if path.is_symlink():
        path.unlink()
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    mode = 0o755 if executable else 0o644
    os.chmod(path, mode)
    return path


def write_json(out_dir: Path, rel: str | Path, obj, *,
               sort_keys: bool = True) -> Path:
    return write_text(out_dir, rel, json_text(obj, sort_keys=sort_keys))


def copy_skill(source: Source, out_dir: Path,
               rel: str | Path = Path("skills") / "truequery") -> list[Path]:
    """Copy the skill folder byte for byte (LF endings) to out_dir/rel."""
    written = []
    for name in source.skill_files():
        text = (source.skill_dir / name).read_text(encoding="utf-8")
        written.append(write_text(out_dir, Path(rel) / name, text))
    return written


_LAUNCHER_SH = """#!/bin/sh
# `truequery` for the agent, in TrueQuery's package for {agent}. The skill
# runs this launcher (`../../bin/truequery` from its folder) when another
# `truequery` comes first on PATH. It runs the engine this package was
# built with, from PyPI, through uv's `uvx`; nothing is installed into the
# user's own Python.
# PYTHONPATH and PYTHONHOME are the user's settings for their own Python
# work; the engine needs neither, and an empty or relative PYTHONPATH entry
# means the current folder, the project.
unset PYTHONPATH PYTHONHOME
if command -v uvx >/dev/null 2>&1; then
  exec uvx --from "truequery=={version}" truequery "$@"
fi
echo "truequery: this TrueQuery package runs its checker with uv's uvx, which isn't installed. Install uv from https://docs.astral.sh/uv/ and try again." >&2
exit 127
"""

_LAUNCHER_CMD = """@echo off
rem `truequery` for the agent on Windows, in TrueQuery's package for
rem {agent}. It runs the engine this package was built with, from PyPI,
rem through uv's uvx (the sh script beside this file does the same).
setlocal EnableExtensions DisableDelayedExpansion
set "NoDefaultCurrentDirectoryInExePath=1"
rem (cmd.exe then looks for commands on PATH only, not in the current
rem folder; uvx is called by the full path of the uvx.exe found on PATH.)
rem PYTHONPATH and PYTHONHOME are the user's settings for their own Python
rem work; the engine needs neither, and an empty or relative PYTHONPATH
rem entry means the current folder, the project.
set "PYTHONPATH="
set "PYTHONHOME="
set "TQUVX="
for %%I in (uvx.exe) do set "TQUVX=%%~$PATH:I"
if not defined TQUVX (
  echo truequery: this TrueQuery package runs its checker with uv's uvx, which isn't installed. Install uv from https://docs.astral.sh/uv/ and try again. 1>&2
  exit /b 127
)
"%TQUVX%" --from "truequery=={version}" truequery %*
exit /b %ERRORLEVEL%
"""


_GITATTRIBUTES = """# Line endings for this package's launchers in any checkout.
bin/truequery      text eol=lf
bin/truequery.cmd  text eol=crlf
"""


def write_launchers(source: Source, out_dir: Path, agent: str) -> list[Path]:
    """bin/truequery, bin/truequery.cmd and a .gitattributes that pins
    their line endings, for a package that runs the
    published engine (see packaging/targets/README.md). `agent` is the
    agent's display name, for the comment only."""
    fill = {"agent": agent, "version": source.version}
    return [
        # A Windows checkout with core.autocrlf would give the sh launcher
        # CRLF endings, which sh can't run: pin them in the package itself,
        # as the repo's own .gitattributes does for plugin/bin/.
        write_text(out_dir, ".gitattributes", _GITATTRIBUTES),
        write_text(out_dir, Path("bin") / "truequery",
                   _LAUNCHER_SH.format(**fill), executable=True),
        write_text(out_dir, Path("bin") / "truequery.cmd",
                   _LAUNCHER_CMD.format(**fill)),
    ]


# --------------------------------------------------------------- results


@dataclasses.dataclass(frozen=True)
class Result:
    """What a target's validate() returns. `skipped` is never a pass."""

    status: str              # "passed", "failed" or "skipped"
    detail: str              # one line for the summary
    command: tuple = ()      # the validator command, when one ran
    output: str = ""         # its stdout and stderr

    def __post_init__(self):
        if self.status not in ("passed", "failed", "skipped"):
            raise ValueError(f"bad status {self.status!r}")


def run_validator(command: list[str], *, cwd: Path | None = None,
                  timeout: int = 120,
                  fails_on: Callable[[str], str | None] | None = None
                  ) -> Result:
    """Run an agent's own validator if it is on PATH. Not on PATH:
    "skipped: <name> not installed". `fails_on(output)` may return a
    reason to fail a run that exited 0 (a validator that only warns)."""
    exe = shutil.which(command[0])
    if exe is None:
        return Result("skipped", f"skipped: {command[0]} not installed")
    try:
        proc = subprocess.run([exe, *command[1:]], cwd=cwd,
                              capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return Result("failed", f"{' '.join(command)}: timed out",
                      tuple(command))
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        return Result("failed", f"{' '.join(command)}: exit "
                      f"{proc.returncode}", tuple(command), output)
    reason = fails_on(output) if fails_on else None
    if reason:
        return Result("failed", f"{' '.join(command)}: {reason}",
                      tuple(command), output)
    return Result("passed", f"{' '.join(command)}: passed",
                  tuple(command), output)


# ---------------------------------------------------------------- loader


@dataclasses.dataclass(frozen=True)
class Target:
    name: str
    output: str       # folder relative to the repo root, POSIX form
    manages: str      # "files" or "tree"
    module: object

    def build(self, source: Source, out_dir: Path) -> list[Path]:
        return self.module.build(source, out_dir)

    def validate(self, out_dir: Path) -> Result:
        return self.module.validate(out_dir)


def targets_dir(root: Path) -> Path:
    return Path(root) / "packaging" / "targets"


def load_target(root: Path | str, name: str) -> Target:
    if not isinstance(name, str) or not _TARGET_NAME.fullmatch(name):
        raise BuildError(f"{name!r} is not a target name (lowercase "
                         "letters, digits and -, a folder under "
                         "packaging/targets/)")
    path = targets_dir(Path(root)) / name / "target.py"
    if not path.is_file():
        raise BuildError(f"target missing: {name} "
                         f"(no packaging/targets/{name}/target.py)")
    mod_name = f"{MODULE_NAME}_target_{name}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    for attr in ("OUTPUT", "MANAGES", "build", "validate"):
        if not hasattr(module, attr):
            raise BuildError(f"{path}: missing {attr}")
    output = Path(module.OUTPUT)
    if output.is_absolute() or ".." in output.parts:
        raise BuildError(f"{path}: OUTPUT must be relative, with no ..")
    if module.MANAGES not in MANAGES:
        raise BuildError(f"{path}: MANAGES must be one of {MANAGES}")
    if module.MANAGES == "tree" and output.parts[:1] != ("packages",):
        raise BuildError(f"{path}: a tree target builds under packages/")
    return Target(name, output.as_posix(), module.MANAGES, module)


def target_names(root: Path | str) -> list[str]:
    """The plan's targets, then any other found on disk."""
    found = sorted(p.parent.name
                   for p in targets_dir(Path(root)).glob("*/target.py"))
    return list(EXPECTED_TARGETS) + [n for n in found
                                     if n not in EXPECTED_TARGETS]


# ----------------------------------------------------------------- build


@dataclasses.dataclass
class Outcome:
    name: str
    output: str = ""
    files: list = dataclasses.field(default_factory=list)  # relative, POSIX
    error: str = ""            # "target missing: …" or a BuildError
    result: Result | None = None
    bytes: int = 0


def _rel(root: Path, path: Path) -> str:
    """path relative to root, POSIX form, without following links."""
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(root))
    if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
        raise BuildError(f"{path}: outside {root}")
    return Path(rel).as_posix()


def _linked_part(root: Path, rel: str) -> str | None:
    """The first part of root/rel (below root, rel itself included) that
    is a link, as a relative path; None when there is none."""
    here = root
    parts = Path(rel).parts
    for i, part in enumerate(parts):
        here = here / part
        if here.is_symlink():
            return Path(*parts[:i + 1]).as_posix()
    return None


def build_into(source: Source, out_root: Path, names: Iterable[str]
               ) -> list[Outcome]:
    """Build each named target into out_root/<its OUTPUT>. Two targets may
    write the same file only with the same bytes (claude and muse share
    plugin/); anything else is an error."""
    out_root = Path(out_root)
    owners: dict[str, tuple[str, bytes]] = {}
    outcomes = []
    for name in names:
        outcome = Outcome(name)
        outcomes.append(outcome)
        try:
            target = load_target(source.root, name)
        except BuildError as exc:
            outcome.error = str(exc)
            continue
        outcome.output = target.output
        out_dir = out_root / target.output
        linked = _linked_part(out_root, target.output)
        if linked:
            outcome.error = (f"{linked} is a link; the build never writes "
                             "through one")
            continue
        stage = None
        if target.manages == "tree":
            if out_dir.is_symlink() or (out_dir.exists()
                                        and not out_dir.is_dir()):
                outcome.error = f"{target.output} is not a plain folder"
                continue
            # Build beside the package, then swap it in: a build that fails
            # half-way leaves the committed package as it was.
            out_dir.parent.mkdir(parents=True, exist_ok=True)
            stage = Path(tempfile.mkdtemp(prefix=f".{out_dir.name}-build-",
                                          dir=out_dir.parent))
            os.chmod(stage, 0o755)
        try:
            try:
                written = target.build(source, stage or out_dir)
            except BuildError as exc:
                outcome.error = str(exc)
                continue
            except Exception as exc:  # a bug in a target: say which
                outcome.error = (f"the target failed: "
                                 f"{type(exc).__name__}: {exc}")
                continue
            base = stage or out_dir
            found = []
            for path in sorted(set(written)):
                inner = _rel(base, path)
                rel = (Path(target.output) / inner).as_posix()
                data = Path(path).read_bytes()
                prior = owners.get(rel)
                if prior and prior[1] != data:
                    raise BuildError(f"{rel}: written by {prior[0]} and "
                                     f"{name} with different contents")
                owners.setdefault(rel, (name, data))
                found.append(rel)
                outcome.bytes += len(data)
            outcome.files = found
            if stage is not None:
                if out_dir.exists():
                    shutil.rmtree(out_dir)
                os.replace(stage, out_dir)
                stage = None
        finally:
            # Whatever went wrong, no build folder is left behind.
            if stage is not None and stage.exists():
                shutil.rmtree(stage)
    return outcomes


def _mode_bits(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode) & 0o111


def _same(fresh: Path, committed: Path) -> bool:
    if not committed.is_file() or committed.is_symlink():
        return False
    if filecmp.cmp(fresh, committed, shallow=False):
        pass
    else:
        # A Windows checkout may turn LF into CRLF (core.autocrlf); that
        # is the same file to git, so it is the same file here.
        a = fresh.read_bytes().replace(b"\r\n", b"\n")
        b = committed.read_bytes().replace(b"\r\n", b"\n")
        if a != b:
            return False
    if os.name == "posix" and _mode_bits(fresh) != _mode_bits(committed):
        return False
    return True


def _committed_entries(root: Path, output: str) -> list[tuple[str, str]]:
    """Every entry of a committed package, (relative path, "file" or
    "link"), sorted, never following a link. Nothing is ignored: a
    .DS_Store or a .pyc committed into a package is a difference too."""
    top = root / output
    if top.is_symlink():
        return [(output, "link")]
    entries = []
    for here, dirs, files in os.walk(top, followlinks=False):
        for name in dirs + files:
            path = Path(here) / name
            rel = _rel(root, path)
            if path.is_symlink():
                entries.append((rel, "link"))
            elif name in files:
                entries.append((rel, "file"))
    return sorted(entries)


def check(source: Source, names: Iterable[str]) -> tuple[list[Outcome],
                                                         list[str]]:
    """Build into a temporary folder and compare with what is committed
    in source.root. Returns the outcomes and one line per difference;
    no lines means the committed packages are a fresh build."""
    problems: list[str] = []
    seen: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="tq-packages-") as tmp:
        tmp_root = Path(tmp)
        outcomes = build_into(source, tmp_root, names)
        for outcome in outcomes:
            if outcome.error:
                problems.append(f"{outcome.name}: {outcome.error}")
                continue
            target = load_target(source.root, outcome.name)
            linked = _linked_part(source.root, target.output)
            if linked:
                problems.append(f"{outcome.name}: {linked}: a link; a "
                                "committed package is a plain folder")
                continue
            for rel in outcome.files:
                if rel in seen:
                    continue   # shared with an earlier target: said once
                seen.add(rel)
                committed = source.root / rel
                if not _same(tmp_root / rel, committed):
                    state = ("a link, not in a fresh build"
                             if committed.is_symlink()
                             else "missing" if not committed.exists()
                             else "differs")
                    problems.append(f"{outcome.name}: {rel}: {state}")
            if target.manages == "tree":
                fresh = set(outcome.files)
                for rel, kind in _committed_entries(source.root,
                                                    target.output):
                    if kind == "link" and rel in fresh:
                        continue   # already said above
                    if kind == "link":
                        problems.append(f"{outcome.name}: {rel}: a link, "
                                        "not in a fresh build")
                    elif rel not in fresh:
                        problems.append(f"{outcome.name}: {rel}: "
                                        "not in a fresh build")
    return outcomes, problems


def validate_all(source: Source, outcomes: list[Outcome]) -> None:
    for outcome in outcomes:
        if outcome.error:
            continue
        target = load_target(source.root, outcome.name)
        outcome.result = target.validate(source.root / target.output)
