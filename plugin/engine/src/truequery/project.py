"""Project context: discovery, DATA.md, contracts, stack/dialect detection.

Offline and deterministic. DATA.md carries a machine-readable
``tq-config`` fence; everything else in the file is human prose.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

from truequery import contract_v2
from truequery import safewrite
from truequery.analyzers import sql as analyzer

SKIP_DIRS = ("target", "dbt_packages", "node_modules", ".venv", ".git",
             ".truequery", "__pycache__")
# .sql, plus Jinja-flavoured dbt files the engine strips (case-insensitive).
SQL_SUFFIXES = (".sql", ".jinja", ".dbt")


def is_sql_path(path: str) -> bool:
    return path.lower().endswith(SQL_SUFFIXES)

DEFAULT_MODES = {
    "dbt": (("models/**/*.sql", "build"),
            ("snapshots/**/*.sql", "change"),
            ("analyses/**/*.sql", "explore"),
            ("tests/**/*.sql", "assure"),
            ("data-tests/**/*.sql", "assure"),
            ("macros/**/*.sql", "build")),
    "sqlmesh": (("models/**/*.sql", "build"),
                ("audits/**/*.sql", "assure"),
                ("tests/**/*.sql", "assure")),
    "plain": (("**/*.sql", "build"),),
}

_TQ_FENCE = re.compile(r"```tq-config\n(.*?)\n```", re.DOTALL)


class ContextError(ValueError):
    pass


class ConfigError(ContextError):
    """A config file the user wrote is unreadable. Never ignored silently:
    a typo must not quietly turn rule settings back to defaults."""


# dbt adapter / common names -> sqlglot dialect names.
DIALECT_ALIASES = {"sqlserver": "tsql", "synapse": "tsql", "mssql": "tsql",
                   "postgresql": "postgres", "pg": "postgres",
                   "spark_sql": "spark", "sparksql": "spark"}


def normalize_dialect(name) -> str | None:
    """A sqlglot dialect name for name, or None for "auto". Raises
    ValueError for a name sqlglot doesn't know: parsing every file with
    the wrong (or no) dialect would report them all as not checked."""
    if name is None or (isinstance(name, str) and not name.strip()):
        return None
    low = str(name).strip().lower()
    if low == "auto":
        return None
    low = DIALECT_ALIASES.get(low, low)
    if low not in Dialect.classes:
        known = ", ".join(sorted(k for k in Dialect.classes if k))
        raise ValueError(f"unknown dialect {name!r} (known: {known})")
    return low


def _yaml_problem(exc) -> str:
    mark = getattr(exc, "problem_mark", None)
    where = f" (line {mark.line + 1})" if mark is not None else ""
    problem = getattr(exc, "problem", None) or str(exc).split("\n")[0]
    return f"{problem}{where}"


def discover(paths: list[str]) -> list[str]:
    """Collect .sql files under paths, skipping build/dependency dirs.

    Returns absolute paths, sorted. Missing paths raise ContextError
    (usage error, exit 2); an empty result is not an error.
    """
    collected: list[str] = []
    for path in paths:
        if os.path.isdir(path):
            for dirpath, dirnames, filenames in os.walk(path):
                dirnames[:] = sorted(d for d in dirnames
                                     if d not in SKIP_DIRS
                                     and not d.startswith("."))
                for name in sorted(filenames):
                    if is_sql_path(name):
                        collected.append(os.path.join(dirpath, name))
        elif os.path.isfile(path):
            # A named non-SQL file (dag.py, schema.yml) is a project
            # file: the engine's project pass reads it, not this one.
            if is_sql_path(path):
                collected.append(os.path.abspath(path))
        else:
            raise ContextError(f"truequery: no such file or directory: {path}")
    return sorted(set(collected))


def _rel(path: str, root: str) -> str:
    """Short path for output: relative when under root, absolute when
    the target lives outside the working directory."""
    try:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
    except ValueError:
        return path
    if rel.startswith(".."):
        return path
    return rel


def detect_stack(root: str, keep=None) -> str:
    """dbt (dbt_project.yml) > sqlmesh (config marker or MODEL block) > plain.

    ``keep`` (optional) is asked about each marker file's path before it
    counts or is opened; a file it refuses is treated as absent."""
    def kept(path: str) -> bool:
        return keep is None or keep(path)

    dbt_project = os.path.join(root, "dbt_project.yml")
    if os.path.isfile(dbt_project) and kept(dbt_project):
        return "dbt"
    for name in ("config.py", "config.yaml", "config.yml"):
        probe = os.path.join(root, name)
        if os.path.lexists(probe) and not kept(probe):
            continue
        try:
            with open(probe, encoding="utf-8") as handle:
                head = handle.read(4000).lower()
        except OSError:
            continue
        if "sqlmesh" in head:
            return "sqlmesh"
    try:
        files = discover([root])
    except ContextError:
        return "plain"
    for path in files[:50]:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read(2000)
        except OSError:
            continue
        if re.match(r"\s*(--[^\n]*\n|\s)*MODEL\s*\(",
                    analyzer.strip_jinja(text), re.IGNORECASE):
            return "sqlmesh"
    return "plain"


def _known_or_none(name) -> str | None:
    try:
        return normalize_dialect(name)
    except ValueError:
        return None  # unknown adapter: let sqlglot auto-detect per file


def _read_yaml_file(path: str):
    try:
        with open(path, encoding="utf-8") as handle:
            return yaml.safe_load(handle)
    except (OSError, ValueError, yaml.YAMLError):
        return None


def detect_dialect(root: str, stack: str) -> str | None:
    """Best-effort dialect from project config. None means per-file auto.

    dbt: the profile named in dbt_project.yml, its default target's type
    (profiles.yml in the project, else ~/.dbt). SQLMesh: the first
    gateway's connection type."""
    if stack == "dbt":
        project = _read_yaml_file(os.path.join(root, "dbt_project.yml")) or {}
        wanted = project.get("profile") if isinstance(project, dict) else None
        for path in (os.path.join(root, "profiles.yml"),
                     os.path.expanduser("~/.dbt/profiles.yml")):
            data = _read_yaml_file(path)
            if not isinstance(data, dict):
                continue
            profiles = ([data.get(wanted)] if wanted in data
                        else [p for p in data.values() if isinstance(p, dict)])
            for profile in profiles:
                if not isinstance(profile, dict):
                    continue
                outputs = profile.get("outputs") or {}
                target = outputs.get(profile.get("target")) or next(
                    iter(outputs.values()), None)
                if isinstance(target, dict) and target.get("type"):
                    return _known_or_none(target["type"])
    if stack == "sqlmesh":
        for name in ("config.yaml", "config.yml"):
            data = _read_yaml_file(os.path.join(root, name))
            if isinstance(data, dict):
                for gateway in (data.get("gateways") or {}).values():
                    conn = (gateway or {}).get("connection") or {}
                    if conn.get("type"):
                        return _known_or_none(conn["type"])
    return None


def default_config(stack: str, dialect: str | None) -> dict:
    return {"version": 1, "stack": stack, "dialect": dialect,
            "modes": [{"pattern": pat, "mode": mode}
                      for pat, mode in DEFAULT_MODES[stack]]}


def render_data_md(config: dict) -> str:
    lines = [
        "# DATA.md — TrueQuery project context",
        "",
        f"Stack: {config.get('stack', 'plain')} · "
        f"Dialect: {config.get('dialect') or 'auto'} · "
        "Generated by `truequery init` — edit freely, but keep the tq-config block.",
        "",
        "## Owners, layers, SLAs",
        "",
        "<!-- TODO: who owns this data, layer conventions, freshness SLAs. -->",
        "",
        "```tq-config",
        yaml.safe_dump(config, sort_keys=True).rstrip(),
        "```",
        "",
    ]
    return "\n".join(lines)


def load_config(root: str) -> dict | None:
    """Parse the tq-config fence from DATA.md. None when absent; raises
    ConfigError when the fence is there but is not a YAML mapping."""
    try:
        with open(os.path.join(root, "DATA.md"), encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return None
    match = _TQ_FENCE.search(text)
    if not match:
        return None
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ConfigError("DATA.md: the tq-config block is not valid YAML: "
                          f"{_yaml_problem(exc)}") from None
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ConfigError("DATA.md: the tq-config block must be a mapping "
                          "(key: value lines)")
    try:
        data["dialect"] = normalize_dialect(data.get("dialect"))
        if "bases" in data:
            data["bases"] = contract_v2.validate_bases(data.get("bases"))
        if "setup" in data:
            data["setup"] = validate_setup(data.get("setup"))
        if not isinstance(data.get("hook_result_checks", False), bool):
            raise ValueError("hook_result_checks must be true or false")
        if "mysql_functions" in data:
            raise ValueError(mysql_functions_refusal("mysql_functions"))
        if "facts_values" in data:
            raise ValueError(facts_values_refusal("facts_values"))
        if "connections" in data or "default_connection" in data:
            data["connections"], data["default_connection"] = (
                validate_connections(data.get("connections"),
                                     data.get("default_connection")))
    except ValueError as exc:
        raise ConfigError(f"DATA.md tq-config: {exc}") from None
    return data


def dialect_for(config) -> str | None:
    """The dialect a SQL file is parsed and checked with: tq-config's
    `dialect`, else the kind of the database DATA.md declares
    (connection_dialect), else None (auto). Python files put their own
    driver imports between the two: see engine.python_dialect."""
    if not isinstance(config, dict):
        return None
    return config.get("dialect") or connection_dialect(config)


def connection_dialect(config) -> str | None:
    """The kind of the database DATA.md declares: the default
    connection's, or the one kind every connection shares (each kind is
    also a sqlglot dialect name); None with no connections or mixed kinds
    and no default. Without it, a project that declares only a SQLite
    database parses its SQL with no dialect, and backtick-quoted names
    read as "could not parse"."""
    if not isinstance(config, dict):
        return None
    conns = config.get("connections")
    if not isinstance(conns, dict) or not conns:
        return None
    default = config.get("default_connection")
    spec = conns.get(default) if isinstance(default, str) else None
    if isinstance(spec, dict) and spec.get("kind") in CONNECTION_KINDS:
        return spec["kind"]
    kinds = {s.get("kind") for s in conns.values() if isinstance(s, dict)}
    if len(kinds) == 1:
        kind = kinds.pop()
        if kind in CONNECTION_KINDS:
            return kind
    return None


SETUP_CAPABILITIES = ("data",)


def validate_setup(block) -> dict:
    """`setup:` in tq-config: the project's answer to each optional
    capability (`data: true` = wanted, `false` = the team said no)."""
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise ValueError("setup must be a mapping, such as `setup: {data: true}`")
    unknown = sorted(str(k) for k in block if k not in SETUP_CAPABILITIES)
    if unknown:
        raise ValueError(f"setup has unknown keys {unknown} (known: "
                         f"{', '.join(SETUP_CAPABILITIES)})")
    for key, value in block.items():
        if not isinstance(value, bool):
            raise ValueError(f"setup.{key} must be true or false")
    return dict(block)


CONNECTION_KINDS = ("sqlite", "duckdb", "postgres", "mysql")
_CONNECTION_KEYS = {
    "sqlite": ("kind", "path", "allow_write_role"),
    "duckdb": ("kind", "path", "allow_write_role"),
    "postgres": ("kind", "dsn_env", "dbt_profile", "allow_write_role"),
    "mysql": ("kind", "dsn_env", "allow_write_role"),
}
# DATA.md is committed: a key with one of these in its name holds a secret.
_SECRET_KEY_PARTS = ("password", "passwd", "token", "secret", "private_key",
                     "privatekey", "passphrase")
# `scheme://user:pass@host`: a connection string with a password in it.
_URI_WITH_PASSWORD = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/?#@\s]*:[^/?#@\s]*@")
_SECRET_FIX = ("DATA.md is committed, so secrets don't belong in it: put the "
               "connection string in an environment variable and name it "
               "with `dsn_env`")


def _key_label(key) -> str:
    """A key as it may appear in an error: only a plain name is echoed."""
    if contract_v2.is_valid_ident(key) and not _URI_WITH_PASSWORD.search(key):
        return str(key)
    return "(a key that isn't a plain name)"


def _find_secret(node, where: str) -> str | None:
    """The first inline secret under `node`, described by key and place,
    never by value."""
    if isinstance(node, dict):
        for key, val in node.items():
            label = _key_label(key)
            if isinstance(key, str):
                if _URI_WITH_PASSWORD.search(key):
                    return (f"{where} has a key that looks like a connection "
                            f"string with a password in it. {_SECRET_FIX}")
                low = key.lower()
                if any(part in low for part in _SECRET_KEY_PARTS):
                    return (f"{where}.{label} holds a secret. {_SECRET_FIX}")
            found = _find_secret(val, f"{where}.{label}")
            if found:
                return found
    elif isinstance(node, list):
        for idx, val in enumerate(node):
            found = _find_secret(val, f"{where}[{idx}]")
            if found:
                return found
    elif isinstance(node, str) and _URI_WITH_PASSWORD.search(node):
        return (f"{where} looks like a connection string with a password in "
                f"it. {_SECRET_FIX}")
    return None


def mysql_functions_refusal(where: str) -> str:
    """Why DATA.md can't list MySQL functions to allow."""
    from truequery import settings
    return (f"{where} can't be set in DATA.md: DATA.md is committed, so a "
            "cloned repo could let any function run. List the functions you "
            f"trust in your own config, {settings.user_config_label()}")


def facts_values_refusal(where: str) -> str:
    """Why DATA.md can't say whether values are kept on this machine."""
    from truequery import settings
    return (f"{where} can't be set in DATA.md, which the whole project shares: "
            "whether values from a database are kept on your machine is your "
            f"own choice. Set it in your own config, {settings.user_config_label()}, "
            "or use --no-values for one database")


def validate_connections(block, default=None) -> tuple[dict, str | None]:
    """`connections:` and `default_connection:` in tq-config.

        connections:
          shop_local: {kind: duckdb, path: data/shop.duckdb}
          prod_ro:    {kind: postgres, dsn_env: TRUEQUERY_PG_DSN}
          sales_ro:   {kind: mysql, dsn_env: TRUEQUERY_MYSQL_DSN}
        default_connection: shop_local

    A local path stays inside the project; a Postgres or MySQL connection
    is named only through an environment variable. Inline secrets are refused, and
    the error names the key and the connection, never the value. Returns
    ({name: {kind, path | dsn_env | dbt_profile}}, default); a connection
    whose DATA.md entry says `allow_write_role: true` also carries
    `allow_write_role_in_data_md: True`."""
    secret = _find_secret({"connections": block, "default_connection": default}, "")
    if secret:
        raise ValueError(secret.lstrip("."))
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise ValueError("connections must be a mapping of name: {kind: …}")
    out: dict[str, dict] = {}
    for name, spec in block.items():
        if not contract_v2.is_valid_ident(name):
            raise ValueError(f"connection name {_key_label(name)} must be a "
                             "plain name (letters, digits, _ or -)")
        where = f"connections.{name}"
        if not isinstance(spec, dict):
            raise ValueError(f"{where} must be a mapping, such as "
                             "`{kind: duckdb, path: data/shop.duckdb}`")
        kind = spec.get("kind")
        if kind not in CONNECTION_KINDS:
            raise ValueError(f"{where}.kind must be one of "
                             f"{', '.join(CONNECTION_KINDS)}")
        if "mysql_functions" in spec:
            raise ValueError(mysql_functions_refusal(f"{where}.mysql_functions"))
        if "facts_values" in spec:
            raise ValueError(facts_values_refusal(f"{where}.facts_values"))
        unknown = sorted(_key_label(k) for k in spec
                         if k not in _CONNECTION_KEYS[kind])
        if unknown:
            raise ValueError(f"{where} has keys a {kind} connection doesn't "
                             f"take: {', '.join(unknown)} (it takes "
                             f"{', '.join(_CONNECTION_KEYS[kind])})")
        allow = spec.get("allow_write_role", False)
        if not isinstance(allow, bool):
            raise ValueError(f"{where}.allow_write_role must be true or false")
        # DATA.md is shared with the project, so it can't let TrueQuery use
        # a database user that can write: only the person's own config can
        # (settings.write_role_allowed). `false` changes nothing; `true` is
        # remembered so that opening this connection is refused with the
        # fix (adapters.connect), while everything else in DATA.md works.
        entry: dict = {"kind": kind}
        if allow:
            entry["allow_write_role_in_data_md"] = True
        if kind == "postgres":
            env = spec.get("dsn_env")
            prof = spec.get("dbt_profile")
            if env is not None and prof is not None:
                raise ValueError(f"{where} sets both dsn_env and dbt_profile; "
                                 "keep one")
            if prof is not None:
                if not isinstance(prof, dict) or set(prof) - {"profile", "target"} \
                        or not contract_v2.is_valid_ident(prof.get("profile")) \
                        or not (prof.get("target") is None
                                or contract_v2.is_valid_ident(prof["target"])):
                    raise ValueError(
                        f"{where}.dbt_profile must be {{profile: <name>, "
                        "target: <name>}} (target is optional)")
                entry["dbt_profile"] = {k: str(v) for k, v in prof.items()
                                        if v is not None}
            elif not isinstance(env, str) or not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*", env):
                raise ValueError(
                    f"{where}.dsn_env must name the environment variable that "
                    "holds the connection string, such as TRUEQUERY_PG_DSN "
                    "(or use dbt_profile: {profile: …, target: …})")
            else:
                entry["dsn_env"] = env
        elif kind == "mysql":
            env = spec.get("dsn_env")
            if not isinstance(env, str) or not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*", env):
                raise ValueError(
                    f"{where}.dsn_env must name the environment variable that "
                    "holds the connection string, such as TRUEQUERY_MYSQL_DSN")
            entry["dsn_env"] = env
        else:
            path = spec.get("path")
            if not isinstance(path, str) or not contract_v2.is_safe_rel_path(path) \
                    or any(ch in path for ch in "*?["):
                raise ValueError(
                    f"{where}.path must be a file path relative to the "
                    "project, without '..', '~' or wildcards")
            entry["path"] = path
        out[str(name)] = entry
    if default is not None:
        if not isinstance(default, str) or default not in out:
            raise ValueError("default_connection must be the name of a "
                             "connection under `connections:`")
    return out, default


def resolve_mode(relpath: str, config: dict | None,
                 override: str | None) -> str:
    if override:
        return override
    if config:
        for entry in config.get("modes", []):
            if _glob_match(relpath, entry.get("pattern", "")):
                return entry.get("mode", "build")
    return "build"


def _glob_match(relpath: str, pattern: str) -> bool:
    """fnmatch plus one glob truth: `**/` spans zero or more dirs, so
    models/**/*.sql also matches models/top-level.sql. Case-sensitive
    (fnmatchcase) for identical results on every OS."""
    if fnmatch.fnmatchcase(relpath, pattern):
        return True
    if "**/" in pattern:
        return fnmatch.fnmatchcase(relpath, pattern.replace("**/", ""))
    return False


# -- contracts ---------------------------------------------------------------
CONTRACT_REQUIRED = ("table", "grain", "keys")
CONTRACT_OPTIONAL = ("version", "partition_key", "pii", "freshness_sla",
                     "allowed_values", "deprecated", "quirks",
                     "columns", "units")


class ContractError(ValueError):
    pass


def _read_contract(path: str):
    """The YAML of a contract. A key written twice is an error: YAML would
    keep the last one, and with it drop a column or a `pii` mark."""
    with open(path, encoding="utf-8") as handle:
        loader = yaml.SafeLoader(handle)
        try:
            node = loader.get_single_node()
            twice = contract_v2.repeated_key(node)
            if twice:
                raise ContractError(f"{path}: {twice[0]!r} is written twice in "
                                    f"the same place (line {twice[1]})")
            return None if node is None else loader.construct_document(node)
        finally:
            loader.dispose()


def load_contract(path: str) -> dict:
    try:
        return _load_contract(path)
    except (TypeError, AttributeError, LookupError, RecursionError) as exc:
        # YAML that Python can't hold or compare (`1:` beside `foo:`)
        raise ContractError(
            f"{path}: can't be read as a contract ({type(exc).__name__}: "
            f"{str(exc)[:120]})") from None


def _load_contract(path: str) -> dict:
    try:
        raw = _read_contract(path)
    except yaml.YAMLError as exc:
        raise ContractError(f"{path}: not valid YAML: {_yaml_problem(exc)}") \
            from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ContractError(f"{path}: cannot read file: {exc}") from None
    except ValueError as exc:                       # a date such as 2024-02-30
        raise ContractError(f"{path}: not valid YAML: {exc}") from None
    if not isinstance(raw, dict):
        raise ContractError(f"{path}: top level must be a mapping")
    version = raw.get("version")
    if isinstance(version, bool) or version not in (None, 1, 2):
        raise ContractError(
            f"{path}: unsupported contract version {version!r} "
            "(expected 1 or 2)")
    if version == 2:
        return contract_v2.validate_contract_v2(
            raw, path, error_cls=ContractError)
    unknown = set(raw) - set(CONTRACT_REQUIRED) - set(CONTRACT_OPTIONAL)
    if unknown:
        raise ContractError(f"{path}: unknown keys {sorted(unknown)}")
    missing = [k for k in CONTRACT_REQUIRED if k not in raw]
    if missing:
        raise ContractError(f"{path}: missing keys {missing}")
    if not isinstance(raw["table"], str) or not raw["table"]:
        raise ContractError(f"{path}: table must be a non-empty string")
    if not isinstance(raw["keys"], list):
        raise ContractError(f"{path}: keys must be a list")
    unclear = contract_v2.unclear_mark(raw)
    if unclear:
        raise ContractError(f"{path}: {unclear}")
    return raw


LINK_OUT = " (a link out of the project)"


class Contracts(dict):
    """{lower(table): contract}, plus what the files that were left out say
    about personal columns: their keys and checks aren't used, their `pii`
    marks are.

    `left_out`: valid contracts that aren't used (a second one for a table).
    `unreadable`: the files (or `contracts/` itself) that can't be read, or
    that mark something personal and have a mistake, so no one can tell what
    they want hidden. Pass the object itself on: a plain copy of the dict
    drops both."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.left_out: list[dict] = []
        self.unreadable: list[str] = []

    def leave_out(self, rel: str, contract: dict) -> None:
        """A valid contract that isn't used."""
        self.left_out.append(contract)
        if contract_v2.pii_marks(contract)[1]:
            self.unreadable.append(rel)

    def leave_out_invalid(self, root: str, rel: str) -> None:
        """A file with a mistake. A link that leaves the project isn't
        followed."""
        path = os.path.join(root, rel)
        real_root, real = os.path.realpath(root), os.path.realpath(path)
        try:
            if not real.startswith(real_root.rstrip(os.sep) + os.sep):
                self.unreadable.append(rel + LINK_OUT)
                return
            with open(path, "rb") as handle:
                text = handle.read()
            if (b"pii" not in text.lower() and b"\0" not in text
                    and b"\\" not in text):
                return     # (UTF-16, or an escaped key, is parsed to be sure)
            says = any([contract_v2.mentions_pii(node)
                        for node in yaml.compose_all(text, yaml.SafeLoader)])
            # `!pii string`, or a stray `!` or `&` before `pii: true`
            says = says or any(
                "pii" in str(t.value).lower() for t in yaml.scan(text, yaml.SafeLoader)
                if isinstance(t, (yaml.TagToken, yaml.AnchorToken)))
        except (OSError, yaml.YAMLError, ValueError, RecursionError):
            says = True
        if says:
            self.unreadable.append(rel)


def _format_keys(keys: list) -> str:
    """Render a keys list with composite keys as (a,b)."""
    parts = []
    for key in keys or []:
        if isinstance(key, list):
            parts.append("(" + ",".join(str(k) for k in key) + ")")
        else:
            parts.append(str(key))
    return ",".join(parts)


def match_contract(name: str, contracts: dict[str, dict]) -> str | None:
    """Key of the contract covering a referenced relation, or None.

    A model may read `raw.fx_rates` (or `{{ source('raw','fx_rates') }}`)
    while the contract declares `table: fx_rates`, so match the exact
    name first, then the unqualified name on both sides.
    """
    low = name.lower()
    if low in contracts:
        return low
    last = low.split(".")[-1]
    if last in contracts:
        return last
    for key in contracts:
        if key.split(".")[-1] in (low, last):
            return key
    return None


def load_contracts(root: str) -> dict[str, dict]:
    """{lower(table): contract} for every contract that loads."""
    return load_contracts_reporting(root)[0]


def is_draft_contract(contract: dict) -> bool:
    """True when a contract is explicitly status: draft or has an unconfirmed
    TODO/unknown grain (such as contracts seeded by `truequery init`)."""
    if contract.get("status") == "draft":
        return True
    return contract_v2.is_unconfirmed_grain(contract.get("grain"))


def load_contracts_reporting(root: str, sources: dict | None = None
                             ) -> tuple[dict[str, dict], list[str]]:
    """({lower(table): contract}, [problem, ...]). The first valid contract
    for a table (sorted by file name) is the contract; any invalid file or
    later duplicate for the same table is left out and named in problems,
    which the receipt prints under "not checked". `sources`, when given,
    is filled with {lower(table): "contracts/<file>"}."""
    out = Contracts()
    seen_files: dict[str, str] = {} if sources is None else sources
    problems: list[str] = []
    cdir = os.path.join(root, "contracts")
    if not os.path.isdir(cdir):
        if os.path.islink(cdir):
            problems.append("contracts/: a link that doesn't lead to a folder "
                            "that can be read")
            out.unreadable.append("contracts/")
        return out, problems
    try:
        config = load_config(root)
        bases = (config or {}).get("bases") or {}
    except ConfigError:
        bases = {}
    try:
        names = sorted(os.listdir(cdir))
    except OSError as exc:
        problems.append(f"contracts/: cannot read directory: {exc}")
        out.unreadable.append("contracts/")   # any file there could mark any column
        return out, problems
    for name in names:
        if not name.lower().endswith((".yaml", ".yml")):
            continue
        rel_path = f"contracts/{name}"
        try:
            contract = load_contract(os.path.join(cdir, name))
        except (OSError, ValueError) as exc:
            problems.append(str(exc).replace(cdir + os.sep, "contracts/"))
            out.leave_out_invalid(root, rel_path)
            continue
        base_problems = contract_v2.check_contract_bases(
            contract, bases, rel_path)
        if base_problems:
            problems.extend(base_problems)
            out.leave_out(rel_path, contract)
            continue
        t_key = contract["table"].lower()
        if t_key in seen_files:
            prev = seen_files[t_key]
            problems.append(
                f"{rel_path}: duplicate contract for dataset "
                f"{contract['table']!r} (already defined in {prev})")
            out.leave_out(rel_path, contract)
            continue
        seen_files[t_key] = rel_path
        out[t_key] = contract
        if contract_v2.pii_marks(contract)[1]:
            out.unreadable.append(rel_path)
    return out, problems


def contract_files(root: str) -> dict[str, str]:
    """{lower(table): contracts/<file>} for the contracts
    `load_contracts_reporting` keeps, to cite where a fact was declared."""
    sources: dict = {}
    load_contracts_reporting(root, sources=sources)
    return sources


def load_metrics(root: str) -> dict[str, dict]:
    """{lower(metric): metric} for every metric in metrics/*.yaml that loads."""
    return load_metrics_reporting(root)[0]


def load_metrics_reporting(
    root: str,
    contracts: dict[str, dict] | None = None,
    sources: dict | None = None,
) -> tuple[dict[str, dict], list[str]]:
    """({lower(metric): metric}, [problem, ...]) for metrics/*.yaml.
    `sources`, when given, is filled with {lower(metric): "metrics/<file>"}."""
    if contracts is None:
        contracts, _ = load_contracts_reporting(root)
    return contract_v2.load_metrics_reporting(
        root, contracts=contracts, match_fn=match_contract, sources=sources)


def declaration_source(root: str, kind: str, name: str) -> str | None:
    """The file that declares a contract (`kind` "contract", by dataset or
    table name) or a metric (`kind` "metric"), relative to the root, e.g.
    `contracts/orders.yaml`; None when none loads."""
    sources: dict = {}
    if kind == "metric":
        load_metrics_reporting(root, sources=sources)
        return sources.get(str(name).lower())
    contracts, _ = load_contracts_reporting(root, sources=sources)
    key = match_contract(str(name), contracts)
    return sources.get(key) if key is not None else None


def metrics_for_tables(tables: list[str], contracts: dict[str, dict],
                       metrics: dict[str, dict]) -> dict[str, dict]:
    """Return {metric_name: metric} for every metric whose dataset matches
    one of `tables` (via `match_contract` or direct case-insensitive name)."""
    matched_keys = {match_contract(t, contracts) for t in tables} - {None}
    table_lows = {t.lower() for t in tables} | {
        t.split(".")[-1].lower() for t in tables}
    out: dict[str, dict] = {}
    for _, metric in sorted(metrics.items()):
        ds = metric["dataset"]
        m_key = match_contract(ds, contracts)
        if ((m_key is not None and m_key in matched_keys)
                or ds.lower() in table_lows):
            out[metric["metric"]] = metric
    return out


def _find_project_root(start_path: str, fallback: str) -> str:
    """Nearest ancestor directory containing DATA.md or contracts/."""
    cur = (os.path.abspath(start_path)
           if os.path.isdir(start_path)
           else os.path.dirname(os.path.abspath(start_path)))
    while True:
        if (os.path.isfile(os.path.join(cur, "DATA.md"))
                or os.path.isdir(os.path.join(cur, "contracts"))
                or os.path.isdir(os.path.join(cur, "metrics"))):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return fallback
        cur = parent


def _listed(folder: str, root: str) -> list[str]:
    try:
        return sorted(os.listdir(folder))
    except OSError as exc:
        raise ContextError(f"{_rel(folder, root)}/: cannot read directory: "
                           f"{exc.strerror or exc}") from None


def validate_contracts_and_metrics(
    root: str,
    paths: list[str] | None = None,
) -> dict:
    """Validate contracts/*.yaml, metrics/*.yaml, and DATA.md bases.

    When `paths` is empty/None, validates `contracts/` and `metrics/` under
    `root`. When `paths` is given, validates those files or folders (plus
    cross-file references against the project's `DATA.md` and `contracts/`).
    Raises ContextError if an explicit path does not exist.
    """
    eff_root = root
    if paths:
        first_abs = os.path.abspath(paths[0])
        if os.path.exists(first_abs):
            eff_root = _find_project_root(first_abs, root)
    config = load_config(eff_root)  # raises ConfigError on malformed DATA.md
    bases = (config or {}).get("bases") or {}
    connections = (config or {}).get("connections") or {}

    if not paths:
        target_files: list[tuple[str, str]] = []
        for kind_dir, kind in (("contracts", "contract"),
                               ("metrics", "metric")):
            dpath = os.path.join(eff_root, kind_dir)
            if not os.path.isdir(dpath):
                if os.path.islink(dpath):
                    raise ContextError(f"{kind_dir}/: a link that doesn't lead "
                                       "to a folder that can be read")
                continue
            for name in _listed(dpath, root):
                if name.lower().endswith((".yaml", ".yml")):
                    target_files.append((os.path.join(dpath, name), kind))
    else:
        target_files = []
        for raw_p in paths:
            abs_p = os.path.abspath(raw_p)
            if os.path.isdir(abs_p):
                base_name = os.path.basename(abs_p.rstrip("/\\"))
                if base_name in ("contracts", "metrics"):
                    k = "contract" if base_name == "contracts" else "metric"
                    for name in _listed(abs_p, root):
                        if name.lower().endswith((".yaml", ".yml")):
                            target_files.append(
                                (os.path.join(abs_p, name), k))
                else:
                    found_sub = False
                    for sub_dir, k in (("contracts", "contract"),
                                       ("metrics", "metric")):
                        sd = os.path.join(abs_p, sub_dir)
                        if os.path.isdir(sd):
                            found_sub = True
                            for name in _listed(sd, root):
                                if name.lower().endswith((".yaml", ".yml")):
                                    target_files.append(
                                        (os.path.join(sd, name), k))
                    is_proj_root = any(
                        os.path.exists(os.path.join(abs_p, m))
                        for m in ("DATA.md", "dbt_project.yml", ".git"))
                    if not found_sub and not is_proj_root:
                        for name in _listed(abs_p, root):
                            full = os.path.join(abs_p, name)
                            if os.path.isfile(full) and name.endswith(
                                    (".yaml", ".yml")):
                                target_files.append((full, "auto"))
            elif os.path.isfile(abs_p):
                parent = os.path.basename(os.path.dirname(abs_p))
                if parent == "metrics":
                    target_files.append((abs_p, "metric"))
                elif parent == "contracts":
                    target_files.append((abs_p, "contract"))
                else:
                    target_files.append((abs_p, "auto"))
            else:
                raise ContextError(
                    f"no such file or directory: {raw_p}")

    # Sort within each directory by file name so the first contract/metric
    # for a name (sorted by file name) always wins, matching load_contracts.
    seen: set[str] = set()
    resolved_targets: list[tuple[str, str]] = []
    for full_p, kind in sorted(
            target_files,
            key=lambda x: (os.path.dirname(x[0]), os.path.basename(x[0]))):
        if full_p in seen:
            continue
        seen.add(full_p)
        actual_kind = kind
        if actual_kind == "auto":
            raw_doc = _read_yaml_file(full_p)
            if isinstance(raw_doc, dict) and "metric" in raw_doc:
                actual_kind = "metric"
            else:
                actual_kind = "contract"
        resolved_targets.append((full_p, actual_kind))

    ordered_targets = (
        [t for t in resolved_targets if t[1] == "contract"]
        + [t for t in resolved_targets if t[1] == "metric"]
    )

    # Scan contracts/ and metrics/ in sorted filename order so the first valid
    # file for a table/metric is always canonical, even when validating one
    # file on the CLI.
    project_contracts: dict[str, dict] = {}
    first_in_cdir: dict[str, str] = {}
    cdir_eff = os.path.abspath(os.path.join(eff_root, "contracts"))
    if os.path.isdir(cdir_eff):
        for cname in _listed(cdir_eff, root):
            if not cname.lower().endswith((".yaml", ".yml")):
                continue
            cfull = os.path.abspath(os.path.join(cdir_eff, cname))
            crel = _rel(cfull, root)
            try:
                cdoc = load_contract(cfull)
            except (OSError, ValueError):
                continue
            if contract_v2.check_contract_bases(cdoc, bases, crel):
                continue
            t_key = cdoc["table"].lower()
            if t_key not in first_in_cdir:
                first_in_cdir[t_key] = cfull
                project_contracts[t_key] = cdoc

    first_in_mdir: dict[str, str] = {}
    mdir_eff = os.path.abspath(os.path.join(eff_root, "metrics"))
    if os.path.isdir(mdir_eff):
        for mname in _listed(mdir_eff, root):
            if not mname.lower().endswith((".yaml", ".yml")):
                continue
            mfull = os.path.abspath(os.path.join(mdir_eff, mname))
            try:
                mdoc = contract_v2.load_metric(mfull)
            except (OSError, ValueError):
                continue
            m_key = mdoc["metric"].lower()
            if m_key not in first_in_mdir:
                first_in_mdir[m_key] = mfull

    contracts_checked: list[str] = []
    metrics_checked: list[str] = []
    problems: list[dict] = []
    seen_standalone_datasets: dict[str, str] = {}
    seen_standalone_metrics: dict[str, str] = {}

    for full_p, actual_kind in ordered_targets:
        rel_p = _rel(full_p, root)
        if actual_kind == "contract":
            contracts_checked.append(rel_p)
            try:
                contract = load_contract(full_p)
            except (OSError, ValueError) as exc:
                msg = str(exc)
                if msg.startswith(full_p + ": "):
                    msg = msg[len(full_p) + 2:]
                problems.append({"file": rel_p, "kind": "contract",
                                 "message": msg})
                continue
            base_probs = contract_v2.check_contract_bases(
                contract, bases, rel_p)
            if base_probs:
                for b_prob in base_probs:
                    msg = (b_prob[len(rel_p) + 2:]
                           if b_prob.startswith(rel_p + ": ") else b_prob)
                    problems.append({"file": rel_p, "kind": "contract",
                                     "message": msg})
                continue
            for c_prob in contract_v2.check_contract_connection(
                    contract, connections, rel_p):
                msg = (c_prob[len(rel_p) + 2:]
                       if c_prob.startswith(rel_p + ": ") else c_prob)
                problems.append({"file": rel_p, "kind": "contract",
                                 "message": msg})
            ds_key = contract["table"].lower()
            if os.path.dirname(full_p) == cdir_eff:
                first_full = first_in_cdir.get(ds_key)
                if first_full is not None and first_full != full_p:
                    prev = _rel(first_full, root)
                    problems.append({
                        "file": rel_p,
                        "kind": "contract",
                        "message": (f"duplicate contract for dataset "
                                    f"{contract['table']!r} (already defined "
                                    f"in {prev})"),
                    })
                    continue
            else:
                if ds_key in seen_standalone_datasets:
                    prev = seen_standalone_datasets[ds_key]
                    problems.append({
                        "file": rel_p,
                        "kind": "contract",
                        "message": (f"duplicate contract for dataset "
                                    f"{contract['table']!r} (already defined "
                                    f"in {prev})"),
                    })
                    continue
                seen_standalone_datasets[ds_key] = rel_p
                project_contracts[ds_key] = contract
        else:
            metrics_checked.append(rel_p)
            try:
                metric = contract_v2.load_metric(full_p)
            except (OSError, ValueError) as exc:
                msg = str(exc)
                if msg.startswith(full_p + ": "):
                    msg = msg[len(full_p) + 2:]
                problems.append({"file": rel_p, "kind": "metric",
                                 "message": msg})
                continue
            m_key = metric["metric"].lower()
            if os.path.dirname(full_p) == mdir_eff:
                first_mfull = first_in_mdir.get(m_key)
                if first_mfull is not None and first_mfull != full_p:
                    prev = _rel(first_mfull, root)
                    problems.append({
                        "file": rel_p,
                        "kind": "metric",
                        "message": (f"duplicate metric {metric['metric']!r} "
                                    f"(already defined in {prev})"),
                    })
            else:
                if m_key in seen_standalone_metrics:
                    prev = seen_standalone_metrics[m_key]
                    problems.append({
                        "file": rel_p,
                        "kind": "metric",
                        "message": (f"duplicate metric {metric['metric']!r} "
                                    f"(already defined in {prev})"),
                    })
                else:
                    seen_standalone_metrics[m_key] = rel_p
            for m_prob in contract_v2.check_metric_against_contracts(
                    metric, project_contracts, rel_p, match_fn=match_contract):
                msg = (m_prob[len(rel_p) + 2:]
                       if m_prob.startswith(rel_p + ": ") else m_prob)
                problems.append({"file": rel_p, "kind": "metric",
                                 "message": msg})

    problems.sort(key=lambda p: (p["file"], p["message"]))
    return {
        "valid": len(problems) == 0,
        "contracts_checked": contracts_checked,
        "metrics_checked": metrics_checked,
        "bases": sorted(bases.keys()),
        "connections": sorted(connections.keys()),
        "problems": problems,
    }


def _dbt_built_refs(text: str) -> set[str]:
    """Names built by dbt relation builders in the raw text. A ref()
    always names a real model — even when a CTE shadows the same name
    (a model's CTE often reuses an upstream's name)."""
    real = {m.group(1).lower() for m in analyzer._REF_RE.finditer(text)}
    for m in analyzer._SOURCE_RE.finditer(text):
        real.add(f"{m.group(1)}.{m.group(2)}".lower())
    return real


def referenced_tables(text: str, dialect: str | None = None) -> list[str]:
    """Upstream relations a SQL document reads, best effort.

    CTE names defined in the same statement are not tables, and dbt
    {{ ref()/source() }} builders are resolved to real relations by
    the Jinja pass — so neither may surface as CONTRACT_MISSING.
    """
    real = _dbt_built_refs(text)
    refs: list[str] = []
    cleaned = analyzer.strip_comments(analyzer.strip_jinja(text),
                                      dialect or "generic")
    for chunk, _ in analyzer.split_statements(cleaned):
        try:
            stmts = sqlglot.parse(chunk, read=dialect or None)
        except Exception:
            continue
        ctes: set[str] = set()
        for stmt in stmts:
            if stmt is None:
                continue
            for cte in stmt.find_all(exp.CTE):
                name = cte.alias_or_name
                if name:
                    ctes.add(name.lower())
        for stmt in stmts:
            if stmt is None:
                continue
            for table in stmt.find_all(exp.Table):
                parts = [p for p in
                         (table.catalog, table.db, table.name) if p]
                if not parts:
                    continue
                # Skip CTE self-references — unless a dbt builder names
                # the same relation, which always means a real model.
                dotted = ".".join(parts)
                if parts[-1].lower() in ctes and dotted.lower() not in real:
                    continue
                refs.append(dotted)
    seen = set()
    ordered = []
    for ref in refs:
        # Jinja placeholders are template artifacts, not tables.
        if analyzer.JINJA_PH in ref.lower() or "__tq_p" in ref.lower():
            continue  # placeholders (Jinja, Python templates) aren't tables
        if ref.lower() not in seen:
            seen.add(ref.lower())
            ordered.append(ref)
    return ordered


def tables_in_files(paths: list[str], dialect: str | None = None) -> list[str]:
    """Union of referenced tables across files, order-stable, deduped."""
    refs: list[str] = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            continue  # the engine already lists it as not checked
        refs.extend(referenced_tables(text, dialect))
    seen, ordered = set(), []
    for ref in refs:
        if ref.lower() not in seen:
            seen.add(ref.lower())
            ordered.append(ref)
    return ordered


def _test_name(entry) -> tuple[str, dict]:
    """Normalize one dbt test entry to (name, args)."""
    if isinstance(entry, str):
        return entry, {}
    if isinstance(entry, dict) and len(entry) == 1:
        name, args = next(iter(entry.items()))
        return str(name), args if isinstance(args, dict) else {}
    return "", {}


def _dbt_models(data: dict) -> list[dict]:
    """Model specs from a dbt schema YAML doc: name, grain hints, keys,
    allowed values — derived only from declared tests, never invented."""
    specs = []
    for model in data.get("models", []) or []:
        if not isinstance(model, dict) or not model.get("name"):
            continue
        columns = {}
        for col in model.get("columns", []) or []:
            if isinstance(col, dict) and col.get("name"):
                # dbt >= 1.8 renamed tests: to data_tests:
                tests = col.get("tests", col.get("data_tests", [])) or []
                columns[col["name"]] = tests
        specs.append({"name": model["name"],
                      "tests": (model.get("tests",
                                          model.get("data_tests", []))
                                or []),
                      "columns": columns})
    return specs


def _contract_for_spec(spec: dict, source: str) -> str:
    name = spec["name"]
    keys: list[str] = []
    grain = "unknown  # TODO: one row per <what>"
    allowed: dict[str, list] = {}
    unique_combo: list[str] = []
    for entry in spec["tests"]:
        test, args = _test_name(entry)
        base = test.split(".")[-1]
        if base == "unique_combination_of_columns":
            unique_combo = list(args.get("combination_of_columns", []))
        elif base == "unique" and isinstance(args.get("column_name"), str):
            keys.append(args["column_name"])
    for col, tests in spec["columns"].items():
        flags = set()
        for entry in tests:
            test, args = _test_name(entry)
            base = test.split(".")[-1]
            if base in ("unique", "not_null"):
                flags.add(base)
            if base == "accepted_values":
                values = args.get("values")
                if isinstance(values, list):
                    allowed[col] = values
        if "unique" in flags:
            keys.append(col)
        if flags == {"unique", "not_null"} and grain.startswith("unknown"):
            grain = f"one row per {col}"
    if unique_combo:
        grain = f"one row per ({', '.join(unique_combo)})"
        keys.extend(c for c in unique_combo if c not in keys)
    lines = [f"# Seeded by `truequery init` from {source} — grain/keys come from",
             "# declared tests only; everything else is TODO.",
             f"table: {name}",
             f"grain: {grain}",
             f"keys: [{', '.join(keys)}]",
             "partition_key: null  # TODO",
             "pii: []  # TODO: [{column: <name>, masking: hash}]",
             "freshness_sla: null  # TODO"]
    if allowed:
        dumped = yaml.safe_dump({"allowed_values": allowed},
                                sort_keys=True).rstrip()
        lines.append(dumped)
    else:
        lines.append("allowed_values: {}  # TODO")
    lines += ["deprecated: false",
              "quirks: null  # TODO"]
    return "\n".join(lines) + "\n"


def seed_contracts(root: str, plan: list | None = None) -> list[str]:
    """Write the contracts `seed_plan` found (`plan`, or a fresh one)."""
    todo = seed_plan(root) if plan is None else plan
    created: list[str] = []
    # Never through a link: every target is checked before any write
    # (raises safewrite.UnsafePathError).
    safewrite.makedirs(root, os.path.join(root, "contracts"))
    for dest, _spec, _source in todo:
        safewrite.check(root, dest)
    for dest, spec, source in todo:
        with safewrite.open_text(root, dest, "x") as handle:
            handle.write(_contract_for_spec(spec, source))
        created.append(dest)
    return created


def seed_plan(root: str, skipped: list | None = None
              ) -> list[tuple[str, dict, str]]:
    """Seed contracts/ from dbt schema YAML (models: - name: ...).

    Grain/keys/allowed_values come from declared uniqueness and
    accepted-values tests; everything else is an explicit TODO, never
    invented. Existing contracts are always kept. Returns
    [(target path, spec, source)] for `seed_contracts`. A model whose
    name can't be a file name is left out, with (name, source, reason)
    added to `skipped`.
    """
    specs: list[tuple[dict, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in SKIP_DIRS and not d.startswith("."))
        for name in sorted(filenames):
            # dbt schema docs are schema.yml by convention but often
            # <model>.yml — accept any YAML carrying a
            # models: list (_dbt_models ignores the rest).
            if not name.lower().endswith((".yml", ".yaml")):
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path, encoding="utf-8") as handle:
                    data = yaml.safe_load(handle)
            except (OSError, ValueError, yaml.YAMLError):
                continue
            if isinstance(data, dict):
                source = os.path.relpath(path, root).replace(os.sep, "/")
                for spec in _dbt_models(data):
                    reason = safewrite.bad_name(spec["name"])
                    if reason:
                        if skipped is not None:
                            skipped.append((str(spec["name"]), source, reason))
                        continue
                    specs.append((spec, source))
    cdir = os.path.join(root, "contracts")
    todo = [(os.path.join(cdir, f"{spec['name']}.yaml"), spec, source)
            for spec, source in sorted(specs, key=lambda s: str(s[0]["name"]))]
    # Kept: a real file already there. A link there is refused below.
    todo = [t for t in todo
            if os.path.islink(t[0]) or not os.path.lexists(t[0])]
    return todo


def is_contract_or_metric_path(path: str, root: str) -> bool:
    """True for a YAML file in a contracts/ or metrics/ folder under root
    (at any depth: the checks read the nearest such folder)."""
    if not path or not path.lower().endswith((".yaml", ".yml")):
        return False
    real_root = os.path.realpath(root)
    full = os.path.realpath(path if os.path.isabs(path)
                            else os.path.join(root, path))
    rel = os.path.relpath(full, real_root)
    if rel == ".." or rel.startswith(".." + os.sep):
        return False
    return os.path.basename(os.path.dirname(full)) in ("contracts", "metrics")


def contract_dirs(root: str, rel_paths) -> list[str]:
    """The contracts/ and metrics/ folders the checks read for these files:
    <root>/contracts, <root>/metrics, and each file's nearest ones. Paths
    relative to the real root."""
    real_root = os.path.realpath(root)
    found = set()
    for sub in ("contracts", "metrics"):
        if os.path.isdir(os.path.join(real_root, sub)):
            found.add(sub)
    for rel in rel_paths or []:
        cur = os.path.dirname(os.path.realpath(os.path.join(real_root, rel)))
        if not (cur == real_root or cur.startswith(real_root + os.sep)):
            continue
        if os.path.basename(cur) in ("contracts", "metrics"):
            found.add(os.path.relpath(cur, real_root).replace(os.sep, "/"))
        while True:
            for sub in ("contracts", "metrics"):
                cand = os.path.join(cur, sub)
                if os.path.isdir(cand):
                    found.add(os.path.relpath(cand, real_root)
                              .replace(os.sep, "/"))
            if cur == real_root:
                break
            cur = os.path.dirname(cur)
    return sorted(found)


def contracts_fingerprint(root: str, dirs=("contracts", "metrics")
                          ) -> dict[str, str]:
    """Map contract/metric YAML path (relative to the real root, `/`) ->
    SHA-256 of its content, for the given folders."""
    real_root = os.path.realpath(root)
    fp: dict[str, str] = {}
    for sub in dirs:
        folder = os.path.join(real_root, sub)
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith((".yaml", ".yml")):
                continue
            full = os.path.join(folder, name)
            try:
                with open(full, "rb") as handle:
                    digest = hashlib.sha256(handle.read()).hexdigest()
            except OSError:
                continue
            fp[os.path.relpath(full, real_root).replace(os.sep, "/")] = digest
    return fp
