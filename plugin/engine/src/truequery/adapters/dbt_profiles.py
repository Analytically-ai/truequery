"""Read a Postgres connection from dbt's `profiles.yml`, without Jinja.

A connection in DATA.md may say `dbt_profile: {profile: shop, target: dev}`
instead of `dsn_env`. The file is `$DBT_PROFILES_DIR/profiles.yml`, else
`~/.dbt/profiles.yml`. Only two template forms are resolved, each from the
environment:

    {{ env_var('NAME') }}
    {{ env_var('NAME', 'default') }}

Anything else that looks like a template (`{{ var('x') }}`, a filter such
as `| as_number`, `{% if %}`, `{# #}`) fails loudly. Errors name the key and
the environment variable, never a value: a profile holds passwords.
"""

from __future__ import annotations

import os
import re

from truequery.adapters.errors import AdapterError

# One template, the whole `{{ … }}`: env_var with one or two quoted args.
_ENV_VAR = re.compile(
    r"\{\{\s*env_var\(\s*"
    r"(?P<q1>['\"])(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P=q1)"
    r"(?:\s*,\s*(?P<q2>['\"])(?P<default>[^'\"{}]*)(?P=q2))?"
    r"\s*\)\s*\}\}")
_ANY_TEMPLATE = re.compile(r"\{\{|\}\}|\{%|%\}|\{#|#\}")

# profiles.yml keys that become libpq connection parameters.
_PARAM_KEYS = {
    "host": "host", "port": "port", "user": "user", "password": "password",
    "pass": "password", "dbname": "dbname", "database": "dbname",
    "sslmode": "sslmode", "sslrootcert": "sslrootcert",
    "sslcert": "sslcert", "sslkey": "sslkey",
    "connect_timeout": "connect_timeout",
}


class ProfileError(AdapterError):
    """profiles.yml couldn't give a connection. Never quotes a value."""


def profiles_path(environ: dict | None = None) -> str:
    env = os.environ if environ is None else environ
    folder = env.get("DBT_PROFILES_DIR") or os.path.join(
        os.path.expanduser("~"), ".dbt")
    return os.path.join(folder, "profiles.yml")


def resolve_value(value, key: str, environ: dict | None = None):
    """`value` with its env_var templates replaced. Raises ProfileError on
    any other template, naming `key` only."""
    if not isinstance(value, str):
        return value
    env = os.environ if environ is None else environ
    out = []
    pos = 0
    for m in _ENV_VAR.finditer(value):
        out.append(value[pos:m.start()])
        name = m.group("name")
        if name in env:
            out.append(env[name])
        elif m.group("q2") is not None:
            out.append(m.group("default"))
        else:
            raise ProfileError(
                f"profiles.yml: {key} uses the environment variable {name}, "
                "which isn't set")
        pos = m.end()
    out.append(value[pos:])
    # Look for leftovers in the template text only, not in what the
    # environment gave (a password may contain `{{`).
    rest = "".join(value[a:b] for a, b in _gaps(value))
    if _ANY_TEMPLATE.search(rest):
        raise ProfileError(
            f"profiles.yml: {key} uses a template TrueQuery doesn't read "
            "(only {{ env_var('NAME') }} and {{ env_var('NAME', 'default') }} "
            "are supported; no Jinja is run)")
    return "".join(out)


def _gaps(value: str):
    pos = 0
    for m in _ENV_VAR.finditer(value):
        yield pos, m.start()
        pos = m.end()
    yield pos, len(value)


def load_profile(profile: str, target: str | None = None, *,
                 path: str | None = None,
                 environ: dict | None = None) -> dict[str, str]:
    """The libpq parameters (host, port, user, password, dbname, …) of
    `profile`'s `target` (or its default target)."""
    import yaml
    path = path or profiles_path(environ)
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except FileNotFoundError:
        raise ProfileError(
            f"no dbt profiles file at {path} (set DBT_PROFILES_DIR, or use "
            "`dsn_env` instead)") from None
    except OSError as exc:
        raise ProfileError(
            f"can't read {path} ({exc.strerror or type(exc).__name__})") from None
    except yaml.YAMLError:
        raise ProfileError(f"{path} isn't valid YAML") from None
    if not isinstance(data, dict) or not isinstance(data.get(profile), dict):
        raise ProfileError(f"profiles.yml has no profile named {profile}")
    prof = data[profile]
    if target is None:
        target = resolve_value(prof.get("target"), f"{profile}.target", environ)
        if not isinstance(target, str) or not target:
            raise ProfileError(
                f"profiles.yml: {profile} has no default target; name one "
                "with `dbt_profile: {profile: …, target: …}`")
    outputs = prof.get("outputs")
    if not isinstance(outputs, dict) or not isinstance(outputs.get(target), dict):
        raise ProfileError(
            f"profiles.yml: {profile} has no output named {target}")
    out = outputs[target]
    where = f"{profile}.outputs.{target}"
    kind = resolve_value(out.get("type"), f"{where}.type", environ)
    if kind not in ("postgres", "postgresql"):
        raise ProfileError(
            f"profiles.yml: {where} is not a Postgres target "
            "(type must be postgres)")
    params: dict[str, str] = {}
    for key, val in out.items():
        if not isinstance(key, str):
            continue
        # Every value is resolved, so a template anywhere fails loudly,
        # even in a key TrueQuery doesn't use.
        resolved = resolve_value(val, f"{where}.{key}", environ)
        name = _PARAM_KEYS.get(key)
        if name and resolved is not None and resolved != "":
            params[name] = str(resolved)
    if "dbname" not in params:
        raise ProfileError(f"profiles.yml: {where} has no dbname")
    return params
