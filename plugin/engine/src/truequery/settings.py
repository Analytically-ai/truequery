"""Rule settings: humans adjust every rule; agents never do.

Layers, lowest to highest precedence:
  shipped defaults (registry) < user (~/.config/truequery/config.yaml)
  < project (DATA.md tq-config `rules:`, `interrupt_edits`,
    `hook_result_checks`)
  < CLI flags (--rule-tier / --enable-rule / --disable-rule).

Each rule's effective {enabled, tier, severity} remembers which layer
set it. Resolution is total and forgiving of unknown keys; the `rules
set` write path validates strictly instead (see guard()).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re

import yaml

from truequery import project as P
from truequery import std_registry

TIERS = ("immediate", "stop")
SEVERITIES = ("error", "warning", "advisory")
SETTING_KEYS = ("enabled", "tier", "severity")
SOURCE_LABELS = {"user": "user config", "project": "project config",
                 "cli": "CLI flags", "default": "shipped default"}
NOTICE = "[TrueQuery] rule settings changed this session — confirm with the user"


def user_config_path(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    base = env.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, "truequery", "config.yaml")


def cache_base(env: dict | None = None) -> str | None:
    """$XDG_CACHE_HOME (only when absolute, as the XDG spec says), else
    ~/.cache; None when neither is an absolute path (no home folder): then
    nothing is cached, and nothing is ever written relative to the project.
    The hook's session markers and the facts store (`facts.py`) live below
    it."""
    env = os.environ if env is None else env
    xdg = env.get("XDG_CACHE_HOME")
    if xdg and os.path.isabs(xdg):
        return xdg
    home = os.path.expanduser("~")
    return os.path.join(home, ".cache") if os.path.isabs(home) else None


def write_role_snippet(project_root: str, name: str) -> str:
    """`allow_write_role: {<project folder>: [<name>]}`, as one YAML line
    that a person can paste into their own config."""
    real = os.path.realpath(project_root)
    body = yaml.safe_dump({real: [name]}, default_flow_style=True,
                          width=10_000).strip()
    return f"allow_write_role: {body}"


_WRITE_ROLE_SHAPE = ("allow_write_role must be a mapping of project folder "
                     "(a full path) to a list of connection names, such as "
                     "`allow_write_role: {/Users/me/work/shop: [shop_pg]}`")


def _write_role_entries(block, where: str) -> list[tuple[str, list[str]]]:
    """The user config's `allow_write_role:`, validated strictly: every key
    a full path (no `~`, nothing relative), every value a list of plain
    connection names. Raises ConfigError naming the problem."""
    from truequery import contract_v2
    if not isinstance(block, dict):
        raise P.ConfigError(f"{where}: {_WRITE_ROLE_SHAPE}")
    out = []
    for folder, names in block.items():
        if not isinstance(folder, str) or not folder.strip() \
                or "\0" in folder:
            raise P.ConfigError(f"{where}: {_WRITE_ROLE_SHAPE}")
        if folder.startswith("~"):
            raise P.ConfigError(
                f"{where}: allow_write_role: {folder!r} starts with ~; write "
                "the project folder's full path instead")
        if not os.path.isabs(folder):
            raise P.ConfigError(
                f"{where}: allow_write_role: {folder!r} isn't a full path; "
                "write the project folder's full path (the folder that holds "
                "DATA.md)")
        if not isinstance(names, list):
            raise P.ConfigError(
                f"{where}: allow_write_role: {folder!r} must be a list of "
                "connection names, such as [shop_pg]")
        for item in names:
            if not contract_v2.is_valid_ident(item):
                label = (repr(item) if isinstance(item, str) and len(item) <= 60
                         else "an entry")
                raise P.ConfigError(
                    f"{where}: allow_write_role: {folder!r}: {label} isn't a "
                    "connection name (letters, digits, _ or -, as under "
                    "`connections:` in DATA.md)")
        out.append((folder, [str(n) for n in names]))
    return out


def _same_folder(a: str, b: str) -> bool:
    """Both paths name the same folder once links are resolved, by the
    operating system's case rules: equal real paths, or (on a file system
    that ignores case) the same folder on disk."""
    ra, rb = os.path.realpath(a), os.path.realpath(b)
    if os.path.normcase(ra) == os.path.normcase(rb):
        return True
    try:
        return os.path.samefile(ra, rb)
    except OSError:
        return False


def write_role_allowed(project_root: str, name: str,
                       env: dict | None = None) -> bool:
    """True when the person's own config (`user_config_path()`, never
    DATA.md) allows a database user that can write for connection `name` of
    the project in `project_root`:

        allow_write_role:
          /Users/me/work/shop: [shop_pg]

    Only that project folder and that connection name. A broken config is
    a ConfigError, not a quiet no."""
    path = user_config_path(env)
    data = _load_yaml(path)
    if "allow_write_role" not in data:
        return False
    for folder, names in _write_role_entries(data["allow_write_role"], path):
        if name in names and _same_folder(folder, project_root):
            return True
    return False


def _load_yaml(path: str) -> dict:
    """A missing user config is empty; a broken one is a ConfigError. Only
    a regular file is opened (links followed): a pipe would block the hook
    for good, so it reads as missing, like a folder."""
    try:
        raw = _open_regular(path)
        if raw is None:
            return {}
        with io.TextIOWrapper(raw, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except OSError:
        return {}
    except yaml.YAMLError as exc:
        raise P.ConfigError(f"{path}: not valid YAML: "
                            f"{P._yaml_problem(exc)}") from None
    except UnicodeDecodeError:
        raise P.ConfigError(f"{path}: not UTF-8 text") from None
    except RecursionError:
        raise P.ConfigError(f"{path}: nested too deeply to read") from None
    return data if isinstance(data, dict) else {}


MYSQL_FUNCTIONS_KEY = "mysql_functions"
# A function name as MySQL writes one unquoted: letters, digits, _ and $
# (not digits only). No schema: `db.fn()` stays refused.
_FUNCTION_NAME = re.compile(r"[\w$]+")


def user_config_label(env: dict | None = None) -> str:
    """The user config's path as a message shows it (`~` for home)."""
    path = user_config_path(env)
    home = os.path.expanduser("~")
    if home and home != "~" and path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def mysql_functions(path: str | None = None) -> frozenset[str]:
    """The extra MySQL functions the owner trusts (upper case), from the
    user's own config only (`mysql_functions: [name, ...]`), never from
    DATA.md or anything in the repo: a committed list would let a cloned
    repo allow any function. Missing: none. A list that isn't names is a
    ConfigError."""
    shown = path or user_config_label()
    data = _load_yaml(path or user_config_path())
    raw = data.get(MYSQL_FUNCTIONS_KEY)
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or not all(
            isinstance(n, str) and _FUNCTION_NAME.fullmatch(n)
            and not n.isdigit() for n in raw):
        raise P.ConfigError(
            f"{shown}: {MYSQL_FUNCTIONS_KEY} must be a list of function names "
            "(letters, digits, _ and $; no database name), such as "
            "[my_fn, other_fn]")
    return frozenset(n.upper() for n in raw)


FACTS_VALUES_KEY = "facts_values"


def _not_there(path: str) -> bool:
    """Nothing at `path`, and no link on the way that leads nowhere (a home
    folder's files kept elsewhere): then the file only can't be reached."""
    while not os.path.lexists(path):
        above = os.path.dirname(path)
        if above == path:
            return True
        path = above
    return os.path.exists(path)


def facts_values_off(path: str | None = None) -> str:
    """Why no database may keep values in its facts file (`facts.py`), or
    "" when they may: `facts_values: false` in the user's own config. Only
    there: a project can't decide it. A config that can't be read, or says
    neither true nor false, counts as false."""
    where, path = path or user_config_label(), path or user_config_path()
    unread = f"{where} can't be read, so it counts as facts_values: false"
    try:
        raw = _open_regular(path)
        if raw is None:
            return unread
        with raw:
            data = yaml.safe_load(raw.read().decode("utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return "" if _not_there(path) else unread
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        return unread
    if data is None:
        return ""
    if not isinstance(data, dict):
        return unread
    said = data.get(FACTS_VALUES_KEY, True)
    if said is True:
        return ""
    return f"facts_values: false in {where}" if said is False else \
        f"facts_values in {where} must be true or false, so it counts as false"


# -- the user config changed during an agent session ------------------------------
# The hook keeps a fingerprint of the user config when an agent session starts
# (hook.record_user_config_baseline); the receipt and the end of the turn
# name the settings that changed since. Only hashes and setting names are
# kept (in the project's session.json): never the file's text or a value,
# since the file is outside the project and may hold anything (other
# projects' folders, for one).
USER_CONFIG_MAX_BYTES = 1 << 20  # larger: not parsed, its settings not named
USER_CONFIG_STATES = ("absent", "unreadable", "invalid", "large", "ok",
                      "broken")
# Settings TrueQuery reads from the user config: always named in a Changed
# line, never folded into "N other settings".
KNOWN_USER_SETTINGS = ("allow_write_role", "mysql_functions", "facts_values",
                       "rules", "hook_result_checks", "interrupt_edits",
                       "version")
SETTING_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_DIGEST_BUDGET = 100_000   # values (aliases counted once) hashed per file


class _TooBig(Exception):
    pass


def _value_digest(value, memo: dict, budget: list) -> str:
    """A stable hash of a YAML value: mappings and sets don't depend on
    order or on the process's hash seed. A value reached twice through a
    YAML alias is hashed once (memo by id), so a "billion laughs" file
    costs as many steps as it has distinct values; past the budget,
    _TooBig."""
    key = id(value)
    if isinstance(value, (dict, list, tuple, set, frozenset)) and key in memo:
        return memo[key][1]
    budget[0] -= 1
    if budget[0] < 0:
        raise _TooBig
    if isinstance(value, dict):
        parts = sorted(_value_digest(k, memo, budget) + ":"
                       + _value_digest(v, memo, budget)
                       for k, v in value.items())
        blob = "map(" + ",".join(parts) + ")"
    elif isinstance(value, (list, tuple)):
        blob = "seq(" + ",".join(_value_digest(v, memo, budget)
                                 for v in value) + ")"
    elif isinstance(value, (set, frozenset)):
        blob = "set(" + ",".join(sorted(_value_digest(v, memo, budget)
                                        for v in value)) + ")"
    else:
        blob = f"{type(value).__name__}:{value!r}"
    digest = hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        memo[key] = (value, digest)   # kept alive: its id can't be reused
    return digest


def _normalised(name: str, value):
    """`allow_write_role` and `mysql_functions` as TrueQuery reads them
    (folders normalised, names sorted, function names upper case), so
    writing the same setting another way isn't a change."""
    if name == "allow_write_role" and isinstance(value, dict):
        norm: dict[str, list] = {}
        for folder, names in value.items():
            where = (os.path.normpath(folder) if isinstance(folder, str)
                     and folder else repr(folder))
            if isinstance(names, list) and all(isinstance(n, str)
                                               for n in names):
                norm.setdefault(where, []).extend(names)
            else:
                norm.setdefault(where, []).append(repr(names))
        return {k: sorted(set(v)) for k, v in norm.items()}
    if name == MYSQL_FUNCTIONS_KEY and isinstance(value, list) and all(
            isinstance(n, str) for n in value):
        return sorted({n.upper() for n in value})
    return value


def setting_label(key) -> str:
    """A top-level key as the fingerprint keeps it: its name when that is
    plain (letters, digits, _ . -, at most 64), else `other:<hash>`, so a
    name with a newline or a folder path never reaches a receipt or
    session.json."""
    name = str(key)
    if SETTING_NAME.fullmatch(name):
        return name
    return "other:" + hashlib.sha256(name.encode("utf-8", "replace")
                                     ).hexdigest()[:12]


def _config_where(path: str) -> str:
    """A hash of the config's path (not resolved: a link retargeted is a
    change, not another file), so a receipt read with another HOME or
    XDG_CONFIG_HOME than the hook's is never compared with it."""
    return hashlib.sha256(os.path.abspath(path).encode(
        "utf-8", "replace")).hexdigest()


def _open_regular(path: str):
    """A binary file object for `path` if it is a regular file (links
    followed), else None; never blocks on a pipe (opened non-blocking,
    then checked on the open descriptor). Raises OSError."""
    import stat as _stat
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0))
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def user_config_state(path: str | None = None) -> dict:
    """{"state", "sha256", "keys": {name: hash of its value}, "where"} of
    the user config (`user_config_path()`, links followed, as the settings
    are read). state: absent, unreadable (not a regular file, or can't be
    opened), invalid (not UTF-8 YAML key: value settings), large (over
    USER_CONFIG_MAX_BYTES: not parsed; fingerprinted by size, time and its
    first MiB) or ok. Reads one file; never raises, never blocks."""
    path = path or user_config_path()
    out = {"state": "absent", "sha256": None, "keys": {},
           "where": _config_where(path)}
    try:
        handle = _open_regular(path)
    except (FileNotFoundError, NotADirectoryError):
        return out
    except (OSError, ValueError):
        return {**out, "state": "unreadable"}
    if handle is None:   # a folder, a pipe: never read
        return {**out, "state": "unreadable"}
    try:
        with handle:
            data = handle.read(USER_CONFIG_MAX_BYTES + 1)
            if len(data) > USER_CONFIG_MAX_BYTES:
                info = os.fstat(handle.fileno())
                sha = hashlib.sha256(
                    f"{info.st_size}:{info.st_mtime_ns}:".encode()
                    + data).hexdigest()
                return {**out, "state": "large", "sha256": sha}
    except OSError:
        return {**out, "state": "unreadable"}
    sha = hashlib.sha256(data).hexdigest()
    try:
        doc = yaml.safe_load(data.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError, ValueError):
        return {**out, "state": "invalid", "sha256": sha}
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        return {**out, "state": "invalid", "sha256": sha}
    keys: dict[str, str] = {}
    memo: dict = {}
    for key, value in doc.items():
        name = setting_label(key)
        # A budget per setting: a big one can't use up another's.
        budget = [_DIGEST_BUDGET]
        try:
            digest = _value_digest(_normalised(str(key), value), memo, budget)
        except (_TooBig, RecursionError):
            # Too big or deep to hash: tied to the whole file, so any
            # change to the file counts as a change to it.
            digest = "opaque:" + sha
        keys[name] = (digest if name not in keys
                      else hashlib.sha256((keys[name] + digest).encode())
                      .hexdigest())
    return {**out, "state": "ok", "sha256": sha, "keys": keys}


BROKEN_BASELINE = {"state": "broken", "sha256": None, "keys": {}}


def valid_user_config_state(value) -> bool:
    """A fingerprint as user_config_state() makes it (session.json is
    read back from the project, so it is checked, never trusted)."""
    if not isinstance(value, dict):
        return False
    if value.get("state") not in USER_CONFIG_STATES:
        return False
    if not isinstance(value.get("sha256"), (str, type(None))):
        return False
    if not isinstance(value.get("where", ""), str):
        return False
    keys = value.get("keys")
    if not isinstance(keys, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in keys.items()):
        return False
    return isinstance(value.get("edited", False), bool)


def user_config_changes(base, now) -> dict | None:
    """What changed in the user config between two fingerprints, or None.
    {"how": ..., "settings": [(name, "changed" | "added" | "removed")],
    "sets": [names it sets now, or set before it was deleted]}. how:
    changed (settings named), edited (bytes changed, no setting did),
    created, deleted, unreadable, invalid, large, unknown_before (it
    couldn't be read at the baseline and can now), first_edit (the
    session's first hook event edited it: the earlier version is gone),
    no_record (the session's record of it is damaged). None, too, when the
    two fingerprints are of different files (another HOME or
    XDG_CONFIG_HOME). Names only, never a value."""
    if not valid_user_config_state(now):
        return None
    if isinstance(base, dict) and base.get("state") == "broken":
        return {"how": "no_record", "settings": [], "sets": []}
    if not valid_user_config_state(base):
        return None
    if base.get("where") and base["where"] != now.get("where"):
        return None
    out = _compare_user_config(base, now)
    if base.get("edited") and (out is None
                               or out["how"] in ("changed", "edited")):
        return {"how": "first_edit", "settings": [],
                "sets": sorted(now["keys"]) if now["state"] == "ok" else []}
    return out


def _compare_user_config(base: dict, now: dict) -> dict | None:
    b, n = base["state"], now["state"]
    if b == n and base["sha256"] == now["sha256"]:
        return None   # same bytes (absent and unreadable: nothing to tell)
    if n == "absent":
        return {"how": "deleted", "settings": [],
                "sets": sorted(base["keys"]) if b == "ok" else []}
    if n == "unreadable":
        return {"how": "unreadable", "settings": [], "sets": []}
    if b == "absent":
        return {"how": "created" if n == "ok" else n, "settings": [],
                "sets": sorted(now["keys"]) if n == "ok" else [],
                "created": True}
    if n in ("invalid", "large"):
        return {"how": n, "settings": [], "sets": []}
    if b != "ok":   # couldn't read it then (unreadable, invalid, large)
        return {"how": "unknown_before", "settings": [],
                "sets": sorted(now["keys"])}
    before, after = base["keys"], now["keys"]
    settings = [(k, "added" if k not in before else
                 "removed" if k not in after else "changed")
                for k in sorted(set(before) | set(after))
                if before.get(k) != after.get(k)]
    if not settings:
        return {"how": "edited", "settings": [], "sets": []}
    return {"how": "changed", "settings": settings, "sets": []}


def _clean_entry(raw) -> dict:
    """One rule's settings from a config layer; unknown keys/values
    dropped (typo safety), because a settings file must never crash
    the checker."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    if raw.get("enabled") in (True, False):
        out["enabled"] = raw["enabled"]
    elif isinstance(raw.get("enabled"), str):
        low = raw["enabled"].lower()
        if low in ("on", "true"):
            out["enabled"] = True
        elif low in ("off", "false"):
            out["enabled"] = False
    if isinstance(raw.get("tier"), str) and raw["tier"] in TIERS:
        out["tier"] = raw["tier"]
    if isinstance(raw.get("severity"), str) and raw["severity"] in SEVERITIES:
        out["severity"] = raw["severity"]
    return out


class Effective:
    """Resolved settings: per-rule effective fields + their sources."""

    def __init__(self, rules, interrupt_edits, interrupt_source,
                 hook_result_checks=True, hook_result_source="default"):
        self.rules = rules  # slug -> {enabled, tier, severity|None, source}
        self.interrupt_edits = interrupt_edits
        self.interrupt_source = interrupt_source
        # The hook runs the result checks itself (hookquery.py) on SQLite
        # and DuckDB; on by default, `hook_result_checks: false` turns it off.
        self.hook_result_checks = hook_result_checks
        self.hook_result_source = hook_result_source

    def check_map(self) -> dict:
        """{slug: {enabled, tier, severity}} for the analyzer."""
        return {slug: {"enabled": r["enabled"], "tier": r["tier"],
                       "severity": r["severity"]}
                for slug, r in self.rules.items()}

    def settings_line(self) -> str | None:
        """Receipt line, or None when nothing differs from defaults."""
        adjusted = [(slug, r["source"])
                    for slug, r in sorted(self.rules.items())
                    if self._differs(slug, r, std_registry.RECORDS)]
        clauses = []
        if adjusted:
            by_source: dict[str, int] = {}
            for _, source in adjusted:
                by_source[source] = by_source.get(source, 0) + 1
            if len(by_source) == 1:
                (source,) = by_source
                clauses.append(
                    f"rule settings: {len(adjusted)} adjusted by "
                    f"{SOURCE_LABELS[source]}")
            else:
                parts = ", ".join(
                    f"{SOURCE_LABELS[source]} × {count}"
                    for source, count in sorted(by_source.items()))
                clauses.append(
                    f"rule settings: {len(adjusted)} adjusted ({parts})")
        if not self.interrupt_edits:
            clauses.append(
                f"interrupt_edits: off ({SOURCE_LABELS[self.interrupt_source]})")
        if not self.hook_result_checks:
            clauses.append(
                "hook_result_checks: off "
                f"({SOURCE_LABELS[self.hook_result_source]})")
        return "; ".join(clauses) if clauses else None

    def fingerprint(self) -> str:
        """Stable hash of every effective rule setting, from any layer, so
        an in-session change in DATA.md or the user config is noticed."""
        doc = {"rules": self.check_map(),
               "interrupt_edits": self.interrupt_edits}
        if self.hook_result_source != "default":
            # Only when a layer sets it, so the fingerprint of a project
            # that never set it is the same before and after the default
            # changed (no false "rule settings changed" after an update),
            # and an explicit `true` gives the same fingerprint as before.
            doc["hook_result_checks"] = self.hook_result_checks
        blob = json.dumps(doc, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    @staticmethod
    def _differs(slug, eff, records) -> bool:
        rec = records.get(slug)
        if rec is None:
            return False
        return (eff["enabled"] != rec["enabled"]
                or eff["tier"] != rec["tier"]
                or eff["severity"] is not None)


def _legacy_overrides(config: dict | None) -> dict:
    """tier_overrides (the old testing knob) read as project-layer tier."""
    raw = (config or {}).get("tier_overrides") or {}
    if not isinstance(raw, dict):
        return {}
    return {slug: {"tier": tier} for slug, tier in raw.items()
            if slug in std_registry.RECORDS and tier in TIERS}


def effective(root: str | None = None, project: dict | None = None,
              user: dict | None = None, cli: dict | None = None) -> Effective:
    """Resolve layered settings. `project`/`user`/`cli` are raw config
    dicts (rules + interrupt_edits + hook_result_checks); pass None to read
    from disk. A `hook_result_checks` that isn't true or false is a
    ConfigError (the project layer's is raised by project.load_config)."""
    if project is None:
        if root is not None:
            project = P.load_config(root) or {}
        else:
            project = {}
    if user is None:
        user = _load_yaml(user_config_path())
    if cli is None:
        cli = {}
    records = std_registry.RECORDS
    layers = [("user", (user or {}).get("rules")),
              ("project", _legacy_overrides(project)),
              ("project", (project or {}).get("rules")),
              ("cli", (cli or {}).get("rules"))]
    rules = {}
    for slug, rec in records.items():
        eff = {"enabled": rec["enabled"], "tier": rec["tier"],
               "severity": None, "source": "default"}
        for source, raw_layer in layers:
            if not isinstance(raw_layer, dict):
                continue
            entry = _clean_entry(raw_layer.get(slug))
            for key, value in entry.items():
                eff[key] = value
                eff["source"] = source
        if not rec["implemented"]:
            # Unimplemented rules can never run, whatever a layer says.
            if eff["tier"] == "immediate":
                eff["tier"] = "stop"
            eff["enabled"] = False
        rules[slug] = eff
    interrupt = True
    interrupt_source = "default"
    for source, raw_layer in [
            ("user", user or {}), ("project", project or {}),
            ("cli", cli or {})]:
        if isinstance(raw_layer.get("interrupt_edits"), bool):
            interrupt = raw_layer["interrupt_edits"]
            interrupt_source = source
    hook_checks, hook_source = True, "default"
    for source, raw_layer in [
            ("user", user or {}), ("project", project or {}),
            ("cli", cli or {})]:
        if "hook_result_checks" not in raw_layer:
            continue
        value = raw_layer["hook_result_checks"]
        if not isinstance(value, bool):
            where = (user_config_path() if source == "user"
                     else "DATA.md tq-config" if source == "project"
                     else "the command line")
            raise P.ConfigError(f"{where}: hook_result_checks must be true "
                                "or false")
        hook_checks, hook_source = value, source
    return Effective(rules, interrupt, interrupt_source, hook_checks,
                     hook_source)


def guard(slug: str, updates: dict, records) -> str | None:
    """Write-path validation for `tq rules set`. Returns an error string
    or None. Enables/immediate on unimplemented rules are refused here,
    and again at resolution (effective()), so hand-edited configs stay
    safe too."""
    rec = records.get(slug)
    if rec is None:
        return f"truequery: unknown rule: {slug}"
    if not updates:
        return ("truequery: nothing to set (pass --enabled, --tier or --severity)")
    if not rec["implemented"]:
        if updates.get("enabled") is True:
            return (f"truequery: {slug} exists as a record but no detector checks "
                    "it yet; it cannot be enabled")
        if updates.get("tier") == "immediate":
            return (f"truequery: {slug} has no detector to run per-edit; "
                    "tier immediate is unavailable")
    return None


def data_md_with_rule(text: str, slug: str, updates: dict) -> str:
    """Return DATA.md `text` with rules[slug] merged into its tq-config
    fence. Raises ValueError when there is no usable fence."""
    match = P._TQ_FENCE.search(text)
    if not match:
        raise ValueError("DATA.md has no ```tq-config fence to edit; "
                         "run `truequery init` first")
    try:
        config = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ValueError("DATA.md tq-config is not valid YAML; fix it "
                         "before changing rule settings") from exc
    if not isinstance(config, dict):
        config = {}
    rules = config.setdefault("rules", {})
    if not isinstance(rules, dict):
        rules = config["rules"] = {}
    rules[slug] = {**_clean_entry(rules.get(slug)), **updates}
    body = yaml.safe_dump(config, sort_keys=True).rstrip()
    return text[:match.start(1)] + body + text[match.end(1):]


def write_user_rule(slug: str, updates: dict, path: str | None = None) -> str:
    path = path or user_config_path()
    config = _load_yaml(path)
    rules = config.setdefault("rules", {})
    if not isinstance(rules, dict):
        rules = config["rules"] = {}
    rules[slug] = {**_clean_entry(rules.get(slug)), **updates}
    config.setdefault("version", 1)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        yaml.safe_dump(config, handle, sort_keys=True)
    return path
