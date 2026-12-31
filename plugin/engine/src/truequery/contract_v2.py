"""Contract Model v2, DATA.md bases, and Metrics (v1) validation.

Offline and deterministic. Sits behind ``project.load_contract`` and
``project.load_contracts_reporting`` so every consumer (engine, context,
review, keylookup, receipt, and ``truequery contract validate``) shares a
single code path.
"""

from __future__ import annotations

import os
import re
import unicodedata

import sqlglot
import yaml
from sqlglot import exp

from truequery import projectread as PR

# Closed vocabularies for Contract v2 and Metric v1.
CONTRACT_V2_KINDS = ("table", "files")
CONTRACT_V2_STATUSES = ("confirmed", "draft")
CONTRACT_V2_FORMATS = ("csv", "jsonl", "json", "parquet")
CONTRACT_V2_WRITE_MODES = ("append", "overwrite_partition", "merge_on_key")
# `reconciles_with[].relation`: owner-declared, no default.
RECONCILE_RELATIONS = ("equal", "subset_of", "superset_of")
RECONCILE_ENTRY_KEYS = frozenset({"against", "relation", "keys", "measures",
                                  "tolerance"})
# Key and measure names go into the comparison's SQL unquoted, as with
# `verify --reconcile --keys`: plain names only.
_RECONCILE_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# `location.delimiter` for CSV files; the default is ",".
CSV_DELIMITERS = (",", ";", "\t", "|")
COLUMN_TYPES = ("string", "integer", "number", "boolean", "date",
                "timestamp", "path")

SIZE_UNITS = ("bytes", "KB", "KiB", "MB", "MiB", "GB", "GiB", "TB", "TiB")
DURATION_UNITS = ("ms", "s", "min", "h", "d")
RATIO_UNITS = ("ratio", "percent", "bps")
MONEY_UNITS = ("minor", "major")
ALL_UNITS = SIZE_UNITS + DURATION_UNITS + RATIO_UNITS + MONEY_UNITS

STATUS_MEANS_CONFIRMED = ("present", "absent_expected", "absent_unexpected")
STATUS_MEANS_DRAFT = STATUS_MEANS_CONFIRMED + ("TODO",)

METRIC_KINDS = ("simple", "ratio")
METRIC_AGGS = ("count", "count_distinct", "sum", "avg", "min", "max")

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
# Validated by regex, never zoneinfo (tzdata may be absent on minimal OS/Windows).
_LOCAL_TZ_RE = re.compile(
    r"^local:[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)+$")
_DURATION_RE = re.compile(r"^[1-9]\d*(?:ms|s|min|h|d)$")
# Names in Contract v2 and Metric v1 allow Unicode letters, digits (plus
# combining marks for NFD strings), `_`, spaces, `-`, and `$`, with `.`
# between non-empty parts in `dataset`, `table`, and `location.relation`.
# Quotes, backticks, `;`, parentheses, `*`, and all other punctuation or
# control characters are rejected.
#
# NOTE FOR PR B: Every identifier interpolated into SQL MUST be quoted
# (e.g. `exp.column(col, quoted=True)` / `exp.table_(..., quoted=True)`) and
# metric SQL MUST be built from the parsed sqlglot AST tree, NEVER from the
# raw `where` text.
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TODO_WORD_RE = re.compile(r"\bTODO\b")

CONTRACT_V2_TOP_KEYS = frozenset({
    "version", "dataset", "table", "meaning", "kind", "status",
    "inferred_from", "location", "grain", "keys", "partition_key",
    "freshness_sla", "deprecated", "quirks", "write_mode", "columns",
    "built_by", "exceptions", "reconciles_with",
})

COLUMN_V2_KEYS = frozenset({
    "type", "nullable", "meaning", "description", "unit", "currency",
    "currency_column", "size_of", "time_zone", "relative_to",
    "status_column", "values", "pii", "status",
})

METRIC_V1_TOP_KEYS = frozenset({
    "version", "metric", "meaning", "kind", "dataset", "numerator",
    "denominator", "measure", "grain", "unit", "owner", "exceptions",
})

MEASURE_KEYS = frozenset({"agg", "column", "where"})

# `exceptions:` in a contract or a metric: the owner's approved waivers of a
# finding the file declares (declared.py). `check` names what a contract's
# exception covers: `key` (its first key as the grain), or, reserved for
# `reconciles_with`, `reconciles_with:<dataset>`. A metric's exception covers
# its one comparison and takes no `check`.
EXCEPTION_KEYS = frozenset({"check", "files", "reason", "expires"})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Exact-type allowlist for metric `where` AST nodes (sqlglot 30.22.0).
# Never use isinstance(..., exp.Func) because exp.And, exp.Is, exp.Like, etc.
# subclass exp.Func in sqlglot.
ALLOWED_WHERE_NODES = frozenset({
    exp.Column, exp.Identifier, exp.Literal, exp.Null, exp.Boolean,
    exp.Neg, exp.Paren,
    exp.And, exp.Or, exp.Not,
    exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
    exp.In, exp.Between, exp.Is, exp.Like, exp.ILike,
})

_PREDICATE_NODES = frozenset({
    exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE,
    exp.In, exp.Between, exp.Is, exp.Like, exp.ILike,
})


def _yaml_problem(exc) -> str:
    mark = getattr(exc, "problem_mark", None)
    where = f" (line {mark.line + 1})" if mark is not None else ""
    problem = getattr(exc, "problem", None) or str(exc).split("\n")[0]
    return f"{problem}{where}"


def _non_empty_str(val) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _is_ident_char(ch: str) -> bool:
    if ch in ("_", " ", "-", "$"):
        return True
    cat = unicodedata.category(ch)
    return cat[0] == "L" or cat == "Nd" or cat in ("Mn", "Mc")


def is_valid_ident(val) -> bool:
    """True when `val` is a single v2/metric name part (Unicode letters,
    decimal digits, `_`, spaces, `-`, `$`; non-empty and without leading or
    trailing spaces). PR B must quote every identifier when building SQL."""
    if not isinstance(val, str) or not val or val != val.strip():
        return False
    if unicodedata.category(val[0]) in ("Mn", "Mc"):
        return False
    return all(_is_ident_char(ch) for ch in val)


def is_valid_dotted_ident(val) -> bool:
    """True when `val` is one or more `.`-separated `is_valid_ident` parts."""
    if not isinstance(val, str) or not val:
        return False
    parts = val.split(".")
    return bool(parts) and all(is_valid_ident(part) for part in parts)


def is_unconfirmed_grain(grain) -> bool:
    """True only when `grain` contains the word TODO or is 'unknown' (including
    the `unknown  # TODO: ...` form `truequery init` writes)."""
    if not isinstance(grain, str):
        return False
    norm = unicodedata.normalize("NFC", grain.strip())
    return bool(_TODO_WORD_RE.search(norm) or norm.lower() == "unknown")


def is_safe_rel_path(val: str) -> bool:
    """True when val is a relative path/glob without '..' or '~' (the rule
    for `location.path`, `location.database` and connection paths)."""
    return _is_safe_rel_path(val)


def _is_safe_rel_path(val: str) -> bool:
    """True when val is a relative path/glob that does not traverse '..' or '~'."""
    if not _non_empty_str(val):
        return False
    norm = val.replace("\\", "/")
    if (norm.startswith("/") or norm.startswith("~")
            or re.match(r"^[A-Za-z]:", norm)):
        return False
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False
    return ".." not in parts and "~" not in parts


def validate_bases(bases, source: str = "DATA.md tq-config") -> dict[str, dict]:
    """Validate optional `bases:` in DATA.md tq-config.

    Accepts either:
      bases:
        data_root: /abs/or/rel/path
        archive:
          env: ARCHIVE_ROOT
          default: ./data/archive
    Returns normalized {base_name: {"env": str | None, "default": str}}.
    Raises ValueError on invalid format.
    """
    if bases is None:
        return {}
    if not isinstance(bases, dict):
        raise ValueError(f"{source}: bases must be a mapping")
    normalized: dict[str, dict] = {}
    for name, spec in bases.items():
        if not is_valid_ident(name):
            raise ValueError(
                f"{source}: base name {name!r} must be a valid identifier")
        if isinstance(spec, str):
            if not _non_empty_str(spec):
                raise ValueError(
                    f"{source}: bases.{name} must be a non-empty path string")
            normalized[name] = {"env": None, "default": spec}
        elif isinstance(spec, dict):
            unknown = set(spec) - {"env", "default"}
            if unknown:
                raise ValueError(
                    f"{source}: bases.{name} has unknown keys {sorted(unknown)}")
            env_var = spec.get("env")
            default_val = spec.get("default")
            if env_var is not None and (
                    not isinstance(env_var, str)
                    or not _ENV_VAR_RE.match(env_var)):
                raise ValueError(
                    f"{source}: bases.{name}.env must be a valid environment "
                    "variable name")
            if default_val is not None and not _non_empty_str(default_val):
                raise ValueError(
                    f"{source}: bases.{name}.default must be a non-empty string")
            if env_var is None and default_val is None:
                raise ValueError(
                    f"{source}: bases.{name} must set 'default' and/or 'env'")
            normalized[name] = {"env": env_var, "default": default_val}
        else:
            raise ValueError(
                f"{source}: bases.{name} must be a string or mapping")
    return normalized


def validate_keys_identifiers(keys, path: str,
                              columns: dict | None = None) -> None:
    if not isinstance(keys, list):
        raise ValueError(f"{path}: keys must be a list")
    col_set = set(columns.keys()) if isinstance(columns, dict) and columns else None
    for idx, item in enumerate(keys):
        if isinstance(item, str):
            if not is_valid_ident(item):
                raise ValueError(
                    f"{path}: keys[{idx}] ({item!r}) must be a plain column "
                    "identifier")
            if col_set is not None and item not in col_set:
                raise ValueError(
                    f"{path}: keys[{idx}] ({item!r}) is not in columns")
        elif isinstance(item, list):
            if not item:
                raise ValueError(
                    f"{path}: composite key keys[{idx}] must be a non-empty "
                    "list of column names")
            for c_idx, col in enumerate(item):
                if not is_valid_ident(col):
                    raise ValueError(
                        f"{path}: keys[{idx}][{c_idx}] ({col!r}) must be a "
                        "plain column identifier")
                if col_set is not None and col not in col_set:
                    raise ValueError(
                        f"{path}: keys[{idx}][{c_idx}] ({col!r}) is not in "
                        "columns")
        else:
            raise ValueError(
                f"{path}: keys[{idx}] must be a column name or list of "
                "column names")


def validate_partition_key_identifiers(part_key, path: str,
                                       columns: dict | None = None) -> None:
    if part_key is None:
        return
    col_set = set(columns.keys()) if isinstance(columns, dict) and columns else None
    if isinstance(part_key, str):
        if not is_valid_ident(part_key):
            raise ValueError(
                f"{path}: partition_key ({part_key!r}) must be a plain column "
                "identifier")
        if col_set is not None and part_key not in col_set:
            raise ValueError(
                f"{path}: partition_key ({part_key!r}) is not in columns")
    elif isinstance(part_key, list):
        if not part_key:
            raise ValueError(
                f"{path}: partition_key list must contain column names")
        for idx, col in enumerate(part_key):
            if not is_valid_ident(col):
                raise ValueError(
                    f"{path}: partition_key[{idx}] ({col!r}) must be a plain "
                    "column identifier")
            if col_set is not None and col not in col_set:
                raise ValueError(
                    f"{path}: partition_key[{idx}] ({col!r}) is not in "
                    "columns")
    else:
        raise ValueError(
            f"{path}: partition_key must be a string, list of strings, or null")


def _validate_location_v2(loc, kind: str, path: str) -> None:
    if kind == "files":
        if not isinstance(loc, dict):
            raise ValueError(
                f"{path}: location is required and must be a mapping when "
                "kind is 'files'")
        unknown = set(loc) - {"path", "base", "format", "delimiter"}
        if unknown:
            raise ValueError(
                f"{path}: location has unknown keys {sorted(unknown)}")
        loc_path = loc.get("path")
        if not isinstance(loc_path, str) or not _is_safe_rel_path(loc_path):
            raise ValueError(
                f"{path}: location.path must be a non-empty relative path "
                "without '..' or '~'")
        fmt = loc.get("format")
        if fmt not in CONTRACT_V2_FORMATS:
            raise ValueError(
                f"{path}: location.format must be one of "
                f"{list(CONTRACT_V2_FORMATS)}")
        base = loc.get("base")
        if base is not None and not is_valid_ident(base):
            raise ValueError(
                f"{path}: location.base must be a valid base identifier or null")
        delim = loc.get("delimiter")
        if delim is not None:
            if fmt != "csv":
                raise ValueError(
                    f"{path}: location.delimiter is only for format: csv")
            if delim not in CSV_DELIMITERS:
                raise ValueError(
                    f"{path}: location.delimiter must be one of "
                    f"{list(CSV_DELIMITERS)}")
    else:
        if loc is None:
            return
        if not isinstance(loc, dict):
            raise ValueError(f"{path}: location must be a mapping or null")
        unknown = set(loc) - {"database", "relation", "base", "connection"}
        if unknown:
            raise ValueError(
                f"{path}: location has unknown keys {sorted(unknown)}")
        db = loc.get("database")
        if db is not None and (
                not isinstance(db, str) or not _is_safe_rel_path(db)):
            raise ValueError(
                f"{path}: location.database must be a non-empty relative path "
                "without '..' or '~'")
        rel = loc.get("relation")
        if rel is not None and not is_valid_dotted_ident(rel):
            raise ValueError(
                f"{path}: location.relation ({rel!r}) must be a plain "
                "table or schema.table identifier")
        base = loc.get("base")
        if base is not None and not is_valid_ident(base):
            raise ValueError(
                f"{path}: location.base must be a valid base identifier or null")
        conn = loc.get("connection")
        if conn is not None:
            if not is_valid_ident(conn):
                raise ValueError(
                    f"{path}: location.connection must be the name of a "
                    "connection in DATA.md")
            if db is not None:
                raise ValueError(
                    f"{path}: location sets both database and connection; "
                    "keep one (a connection names the database in DATA.md)")


def _validate_freshness_v2(freshness, columns: dict, path: str) -> None:
    if freshness is None or isinstance(freshness, str):
        return
    if not isinstance(freshness, dict):
        raise ValueError(
            f"{path}: freshness_sla must be a string, mapping, or null")
    unknown = set(freshness) - {"column", "max_age"}
    if unknown:
        raise ValueError(
            f"{path}: freshness_sla has unknown keys {sorted(unknown)}")
    col = freshness.get("column")
    max_age = freshness.get("max_age")
    if not is_valid_ident(col):
        raise ValueError(
            f"{path}: freshness_sla.column ({col!r}) must be a plain column "
            "identifier")
    if not isinstance(max_age, str) or not _DURATION_RE.match(max_age):
        raise ValueError(
            f"{path}: freshness_sla.max_age must match <int><ms|s|min|h|d> "
            f"(got {max_age!r})")
    if columns:
        if col not in columns:
            raise ValueError(
                f"{path}: freshness_sla.column {col!r} is not in columns")
        col_type = (columns.get(col) or {}).get("type")
        if col_type not in ("timestamp", "date"):
            raise ValueError(
                f"{path}: freshness_sla.column {col!r} must have type "
                f"'timestamp' or 'date' (got {col_type!r})")


def _validate_values_v2(values, col_name: str, is_draft: bool,
                        path: str) -> None:
    allowed_means = STATUS_MEANS_DRAFT if is_draft else STATUS_MEANS_CONFIRMED
    if isinstance(values, list):
        if not values:
            raise ValueError(
                f"{path}: columns.{col_name}.values must not be empty")
        for item in values:
            if not isinstance(item, (str, int, float)) or isinstance(item, bool):
                raise ValueError(
                    f"{path}: columns.{col_name}.values items must be strings "
                    "or numbers")
        return
    if isinstance(values, dict):
        if not values:
            raise ValueError(
                f"{path}: columns.{col_name}.values must not be empty")
        for val_key, meta in values.items():
            if not isinstance(val_key, (str, int, float)) or isinstance(
                    val_key, bool):
                raise ValueError(
                    f"{path}: columns.{col_name}.values keys must be strings "
                    "or numbers")
            if meta is None:
                continue
            if not isinstance(meta, dict):
                raise ValueError(
                    f"{path}: columns.{col_name}.values[{val_key!r}] must be "
                    "a mapping or null")
            unknown = set(meta) - {"means", "meaning"}
            if unknown:
                raise ValueError(
                    f"{path}: columns.{col_name}.values[{val_key!r}] has "
                    f"unknown keys {sorted(unknown)}")
            means = meta.get("means")
            if means is not None and means not in allowed_means:
                if means == "TODO" and not is_draft:
                    raise ValueError(
                        f"{path}: columns.{col_name}.values[{val_key!r}] uses "
                        "means: TODO, which is only allowed when contract "
                        "status is 'draft'")
                raise ValueError(
                    f"{path}: columns.{col_name}.values[{val_key!r}].means "
                    f"must be one of {list(allowed_means)}")
            meaning = meta.get("meaning")
            if meaning is not None and not isinstance(meaning, str):
                raise ValueError(
                    f"{path}: columns.{col_name}.values[{val_key!r}].meaning "
                    "must be a string")
        return
    raise ValueError(
        f"{path}: columns.{col_name}.values must be a non-empty list or mapping")


def _validate_columns_v2(columns, is_draft: bool, path: str) -> dict:
    if columns is None:
        return {}
    if not isinstance(columns, dict):
        raise ValueError(f"{path}: columns must be a mapping")
    for col_name, spec in columns.items():
        if not is_valid_ident(col_name):
            raise ValueError(
                f"{path}: column name {col_name!r} must be a plain column "
                "identifier")
        if not isinstance(spec, dict):
            raise ValueError(
                f"{path}: columns.{col_name} must be a mapping")
        unknown = set(spec) - COLUMN_V2_KEYS
        if unknown:
            raise ValueError(
                f"{path}: columns.{col_name} has unknown keys "
                f"{sorted(unknown)}")
        ctype = spec.get("type")
        if ctype is not None and ctype not in COLUMN_TYPES:
            raise ValueError(
                f"{path}: columns.{col_name}.type must be one of "
                f"{list(COLUMN_TYPES)}")
        nullable = spec.get("nullable")
        if nullable is not None and not isinstance(nullable, bool):
            raise ValueError(
                f"{path}: columns.{col_name}.nullable must be a boolean")
        for text_key in ("meaning", "description"):
            val = spec.get(text_key)
            if val is not None and not isinstance(val, str):
                raise ValueError(
                    f"{path}: columns.{col_name}.{text_key} must be a string")
        unit = spec.get("unit")
        if unit is not None:
            if unit not in ALL_UNITS:
                raise ValueError(
                    f"{path}: columns.{col_name}.unit must be one of "
                    f"{list(ALL_UNITS)}")
            if ctype is not None and ctype not in ("integer", "number"):
                raise ValueError(
                    f"{path}: columns.{col_name}.unit {unit!r} requires "
                    f"numeric type 'integer' or 'number' (got {ctype!r})")
        currency = spec.get("currency")
        currency_col = spec.get("currency_column")
        if currency is not None and (
                not isinstance(currency, str)
                or not _CURRENCY_RE.match(currency)):
            raise ValueError(
                f"{path}: columns.{col_name}.currency must be a 3-letter "
                "uppercase ISO-4217 code (e.g. USD)")
        if currency_col is not None and not is_valid_ident(currency_col):
            raise ValueError(
                f"{path}: columns.{col_name}.currency_column must be a "
                "plain column identifier")
        if currency is not None and currency_col is not None:
            raise ValueError(
                f"{path}: columns.{col_name} cannot set both currency and "
                "currency_column")
        if unit in MONEY_UNITS and currency is None and currency_col is None:
            raise ValueError(
                f"{path}: columns.{col_name} with unit {unit!r} requires "
                "currency or currency_column")
        if (currency is not None or currency_col is not None) and (
                unit not in MONEY_UNITS):
            raise ValueError(
                f"{path}: columns.{col_name} with currency/currency_column "
                "requires unit 'minor' or 'major'")
        tz = spec.get("time_zone")
        if tz is not None:
            if not isinstance(tz, str) or (
                    tz not in ("UTC", "naive")
                    and not _LOCAL_TZ_RE.match(tz)):
                raise ValueError(
                    f"{path}: columns.{col_name}.time_zone must be 'UTC', "
                    "'naive', or 'local:<Area>/<Location>'")
            if ctype != "timestamp":
                raise ValueError(
                    f"{path}: columns.{col_name}.time_zone requires "
                    f"type: timestamp (got {ctype!r})")
        rel_to = spec.get("relative_to")
        if rel_to is not None:
            if not is_valid_ident(rel_to):
                raise ValueError(
                    f"{path}: columns.{col_name}.relative_to must be a "
                    "valid base identifier")
            if ctype != "path":
                raise ValueError(
                    f"{path}: columns.{col_name}.relative_to requires "
                    "type: path")
        size_of = spec.get("size_of")
        if size_of is not None:
            if not is_valid_ident(size_of):
                raise ValueError(
                    f"{path}: columns.{col_name}.size_of must be a plain "
                    "column identifier")
            if unit not in SIZE_UNITS:
                raise ValueError(
                    f"{path}: columns.{col_name}.size_of requires a size "
                    f"unit {list(SIZE_UNITS)} (got {unit!r})")
            if ctype is not None and ctype not in ("integer", "number"):
                raise ValueError(
                    f"{path}: columns.{col_name}.size_of requires numeric "
                    "type 'integer' or 'number'")
        status_col = spec.get("status_column")
        if status_col is not None:
            if not is_valid_ident(status_col):
                raise ValueError(
                    f"{path}: columns.{col_name}.status_column must be a "
                    "plain column identifier")
            if ctype != "path":
                raise ValueError(
                    f"{path}: columns.{col_name}.status_column requires "
                    f"type: path (got {ctype!r})")
        if "values" in spec and spec["values"] is not None:
            _validate_values_v2(spec["values"], col_name, is_draft, path)
        pii = spec.get("pii")
        if "pii" in spec and not isinstance(pii, bool):
            raise ValueError(
                f"{path}: columns.{col_name}.pii must be a boolean"
                + (" (it is empty or null: write true or false)" if pii is None else ""))
        col_status = spec.get("status")
        if col_status is not None:
            if col_status not in CONTRACT_V2_STATUSES:
                raise ValueError(
                    f"{path}: columns.{col_name}.status must be one of "
                    f"{list(CONTRACT_V2_STATUSES)}")
            if col_status == "draft" and not is_draft:
                raise ValueError(
                    f"{path}: columns.{col_name}.status is draft, so the "
                    "contract is a draft too: set status: draft (with "
                    "inferred_from) at the top, or confirm the column")

    # Cross-column checks within the same contract:
    for col_name, spec in columns.items():
        currency_col = spec.get("currency_column")
        if currency_col is not None and currency_col not in columns:
            raise ValueError(
                f"{path}: columns.{col_name}.currency_column references "
                f"unknown column {currency_col!r}")
        size_of = spec.get("size_of")
        if size_of is not None:
            target = columns.get(size_of)
            if not isinstance(target, dict) or target.get("type") != "path":
                raise ValueError(
                    f"{path}: columns.{col_name}.size_of references "
                    f"{size_of!r}, which must be a column with type: path")
        status_col = spec.get("status_column")
        if status_col is not None:
            target = columns.get(status_col)
            t_values = target.get("values") if isinstance(target, dict) else None
            if not isinstance(t_values, dict) or not t_values:
                raise ValueError(
                    f"{path}: columns.{col_name}.status_column references "
                    f"{status_col!r}, which must be a column with values "
                    "mapping each status to `means`")
            missing_means = [
                k for k, v in t_values.items()
                if not isinstance(v, dict) or not v.get("means")
            ]
            if missing_means:
                raise ValueError(
                    f"{path}: columns.{col_name}.status_column references "
                    f"{status_col!r}, whose values {missing_means} are "
                    "missing `means`")
    return columns


def _reconcile_columns(value, where: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where} must be a non-empty list of column names")
    for col in value:
        if not isinstance(col, str) or not _RECONCILE_COLUMN_RE.match(col):
            raise ValueError(
                f"{where} takes plain column names (letters, digits, _), "
                f"not {col!r}")
    if len({c.lower() for c in value}) != len(value):
        raise ValueError(f"{where} names a column twice")
    return value


def _validate_reconciles_with(entries, keys, path: str,
                              dataset: str = "") -> None:
    """`reconciles_with`: which other table or query this dataset must
    agree with, as its owner declared it. `relation` has no default: a
    missing or unknown one is an error, never a guess."""
    if entries is None:
        return
    if not isinstance(entries, list):
        raise ValueError(f"{path}: reconciles_with must be a list")
    from truequery.reconcile import is_relation
    seen: dict[str, int] = {}
    for idx, entry in enumerate(entries):
        where = f"{path}: reconciles_with[{idx}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a mapping (against, relation, "
                             "keys, measures, tolerance)")
        unknown = set(entry) - RECONCILE_ENTRY_KEYS
        if unknown:
            raise ValueError(f"{where} has unknown keys {sorted(unknown)}")
        against = entry.get("against")
        if not _non_empty_str(against):
            raise ValueError(f"{where}: against is required (a table name, "
                             "or a .sql file in the project)")
        if against.lower().endswith(".sql"):
            if not _is_safe_rel_path(against):
                raise ValueError(
                    f"{where}: against ({against!r}) must be a .sql file "
                    "inside the project: a relative path, without '..' or '~'")
            stem = os.path.splitext(os.path.basename(
                against.replace("\\", "/")))[0]
            if dataset and stem.lower() == dataset.lower():
                raise ValueError(
                    f"{where}: against ({against!r}) is named after this "
                    "dataset, so it is the file the comparison checks: it "
                    "would always hold. Name another table or query")
        elif not is_relation(against):
            raise ValueError(
                f"{where}: against ({against!r}) must be a table name "
                "(table or schema.table, plain names) or a .sql file in "
                "the project")
        key = reconcile_against_key(against)
        if key in seen:
            raise ValueError(
                f"{where}: against ({against!r}) is already compared in "
                f"reconciles_with[{seen[key]}]: one entry per table or query "
                "(its id, an exception or a waiver request names it)")
        seen[key] = idx
        if "relation" not in entry or entry.get("relation") is None:
            raise ValueError(
                f"{where}: relation is required: equal, subset_of (every key "
                "of this dataset is in against) or superset_of (every key of "
                "against is in this dataset). Only the owner of the data "
                "knows which holds")
        if entry["relation"] not in RECONCILE_RELATIONS:
            raise ValueError(
                f"{where}: relation must be one of "
                f"{list(RECONCILE_RELATIONS)}, not {entry['relation']!r}")
        if entry.get("keys") is not None:
            _reconcile_columns(entry["keys"], f"{where}: keys")
        else:
            first = keys[0] if isinstance(keys, list) and keys else None
            first = [first] if isinstance(first, str) else first
            if not first:
                raise ValueError(
                    f"{where}: keys are needed: the contract declares no "
                    "keys to default to")
            if not all(_RECONCILE_COLUMN_RE.match(c) for c in first):
                raise ValueError(
                    f"{where}: keys are needed: the contract's first key "
                    f"({', '.join(first)}) isn't plain column names "
                    "(letters, digits, _)")
        measures = entry.get("measures")
        if measures is not None:
            _reconcile_columns(measures, f"{where}: measures")
        tol = entry.get("tolerance")
        if tol is not None:
            if not measures:
                raise ValueError(f"{where}: tolerance applies to measures "
                                 "only, and none are listed")
            if not isinstance(tol, dict) or not tol:
                raise ValueError(f"{where}: tolerance must be a mapping with "
                                 "abs and/or rel")
            bad = set(tol) - {"abs", "rel"}
            if bad:
                raise ValueError(f"{where}: tolerance has unknown keys "
                                 f"{sorted(bad)} (it takes abs, rel)")
            for name, val in tol.items():
                if isinstance(val, str):
                    try:
                        float(val)
                    except ValueError:
                        pass
                    else:
                        raise ValueError(
                            f"{where}: tolerance.{name} ({val!r}) is read as "
                            "text: YAML needs a dot in the mantissa, so write "
                            "1.0e-9 or 0.000000001, not 1e-9")
                if (isinstance(val, bool) or not isinstance(val, (int, float))
                        or val != val or val in (float("inf"),) or val < 0):
                    raise ValueError(f"{where}: tolerance.{name} must be a "
                                     "number, 0 or more")


def reconcile_against_key(against: str) -> str:
    """How two `against` values are compared: a .sql path with `/` and no
    leading `./`, a table name case-insensitively."""
    text = str(against or "").strip()
    if text.lower().endswith(".sql"):
        return _norm_rel(text)
    return text.lower()


def is_reconcile_against(text) -> bool:
    """A table name or a safe relative .sql path, as `against` takes."""
    from truequery.reconcile import is_relation
    if not isinstance(text, str) or not text.strip():
        return False
    if text.lower().endswith(".sql"):
        return _is_safe_rel_path(text)
    return is_relation(text)


def _check_reconcile_exceptions(raw: dict, exceptions: list, path: str
                                ) -> None:
    """A `check: reconciles_with:<against>` exception must name one of
    this contract's reconciles_with entries: an exception for nothing
    would read as approved while covering no comparison."""
    declared = {reconcile_against_key(e.get("against"))
                for e in raw.get("reconciles_with") or []
                if isinstance(e, dict)}
    for i, exc in enumerate(exceptions or []):
        check = str(exc.get("check") or "")
        if not check.startswith("reconciles_with:"):
            continue
        against = check.split(":", 1)[1]
        if reconcile_against_key(against) not in declared:
            raise ValueError(
                f"{path}: exceptions[{i}]: check {check!r} names no "
                "reconciles_with entry of this contract (against must be "
                "written as in reconciles_with)")


def validate_contract_v2(raw: dict, path: str,
                         error_cls: type[Exception] = ValueError) -> dict:
    """Validate a version: 2 contract dict and normalize dataset/table."""
    try:
        return _validate_contract_v2_inner(raw, path)
    except ValueError as exc:
        if error_cls is ValueError:
            raise
        raise error_cls(str(exc)) from None


def _validate_contract_v2_inner(raw: dict, path: str) -> dict:
    unknown = set(raw) - CONTRACT_V2_TOP_KEYS
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    ver = raw.get("version")
    if isinstance(ver, bool) or ver != 2:
        raise ValueError(f"{path}: version must be 2")

    dataset = raw.get("dataset")
    table = raw.get("table")
    if dataset is not None and table is not None and dataset != table:
        raise ValueError(
            f"{path}: dataset ({dataset!r}) and table ({table!r}) must match "
            "when both are given")
    name = dataset if dataset is not None else table
    if not is_valid_dotted_ident(name):
        raise ValueError(
            f"{path}: dataset (or table) is required and must be a plain "
            "table or schema.table identifier")

    kind = raw.get("kind", "table")
    if kind not in CONTRACT_V2_KINDS:
        raise ValueError(
            f"{path}: kind must be one of {list(CONTRACT_V2_KINDS)}")

    status = raw.get("status", "confirmed")
    if status not in CONTRACT_V2_STATUSES:
        raise ValueError(
            f"{path}: status must be one of {list(CONTRACT_V2_STATUSES)}")
    inferred_from = raw.get("inferred_from")
    if status == "draft":
        if not _non_empty_str(inferred_from):
            raise ValueError(
                f"{path}: inferred_from is required when status is 'draft'")
    elif inferred_from is not None and not isinstance(inferred_from, str):
        raise ValueError(f"{path}: inferred_from must be a string or null")

    grain = raw.get("grain")
    if "grain" not in raw or not _non_empty_str(grain):
        raise ValueError(f"{path}: grain must be a non-empty string")
    if status != "draft" and is_unconfirmed_grain(grain):
        raise ValueError(
            f"{path}: grain {grain!r} is unconfirmed (contains TODO or is "
            "'unknown'); confirm the grain or set status: draft")

    if "keys" not in raw:
        raise ValueError(f"{path}: missing keys ['keys']")

    for opt_str in ("meaning", "quirks"):
        val = raw.get(opt_str)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"{path}: {opt_str} must be a string or null")

    deprecated = raw.get("deprecated", False)
    if not isinstance(deprecated, bool):
        raise ValueError(f"{path}: deprecated must be a boolean")

    write_mode = raw.get("write_mode")
    if write_mode is not None and write_mode not in CONTRACT_V2_WRITE_MODES:
        raise ValueError(
            f"{path}: write_mode must be one of "
            f"{list(CONTRACT_V2_WRITE_MODES)}")

    _validate_location_v2(raw.get("location"), kind, path)
    columns = _validate_columns_v2(
        raw.get("columns"), status == "draft", path)
    validate_keys_identifiers(raw["keys"], path, columns=columns)
    validate_partition_key_identifiers(
        raw.get("partition_key"), path, columns=columns)
    _validate_freshness_v2(raw.get("freshness_sla"), columns, path)
    built_by = validate_built_by(raw.get("built_by"), path)
    exceptions = validate_exceptions(raw.get("exceptions"), path,
                                     contract=True)
    _validate_reconciles_with(raw.get("reconciles_with"), raw["keys"], path,
                              dataset=name)
    _check_reconcile_exceptions(raw, exceptions, path)

    out = dict(raw)
    if raw.get("reconciles_with"):
        # A .sql path as one spelling (`/`, no `./`): the id, an exception
        # and a waiver request name the entry by it.
        out["reconciles_with"] = [
            {**e, "against": _norm_rel(e["against"])}
            if str(e["against"]).lower().endswith(".sql") else dict(e)
            for e in raw["reconciles_with"]]
    if built_by is not None:
        out["built_by"] = built_by
    if "exceptions" in raw:
        out["exceptions"] = exceptions
    out["version"] = 2
    out["dataset"] = name
    out["table"] = name
    out["kind"] = kind
    out["status"] = status
    out["deprecated"] = deprecated
    return out


# -- built_by and exceptions (contracts and metrics) ----------------------------

def _norm_rel(val: str) -> str:
    norm = val.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def validate_built_by(raw, path: str) -> list[str] | None:
    """`built_by: [models/orders_daily.sql, ...]`: the files that build the
    dataset. None when absent; `[]` says no file here builds it. Each is a
    relative `.sql` path inside the project (no `..`, `~` or absolute
    path), stored with `/` and without a leading `./`."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"{path}: built_by must be a list of .sql paths "
                         "relative to the project (or [] for none)")
    out = []
    for item in raw:
        if not isinstance(item, str) or not _is_safe_rel_path(item):
            raise ValueError(
                f"{path}: built_by entry {item!r} must be a path relative to "
                "the project, inside it (no '..', '~' or absolute path)")
        if any(ch in item for ch in "*?["):
            raise ValueError(f"{path}: built_by entry {item!r} must name one "
                             "file (no wildcards)")
        if not item.lower().endswith(".sql"):
            raise ValueError(f"{path}: built_by entry {item!r} must be a .sql "
                             "file")
        out.append(_norm_rel(item))
    return out


def parse_expires(val, where: str) -> str:
    """`expires` as YYYY-MM-DD (YAML may already have read it as a date)."""
    import datetime as _dt
    if isinstance(val, _dt.datetime):
        raise ValueError(f"{where}: expires must be a date (YYYY-MM-DD), "
                         "without a time")
    if isinstance(val, _dt.date):
        return val.isoformat()
    if isinstance(val, str) and _DATE_RE.match(val.strip()):
        try:
            return _dt.date.fromisoformat(val.strip()).isoformat()
        except ValueError:
            pass
        raise ValueError(f"{where}: expires {val!r} is not a real date")
    if val is None:
        raise ValueError(f"{where}: expires is required (YYYY-MM-DD): an "
                         "exception always ends")
    raise ValueError(f"{where}: expires must be a date (YYYY-MM-DD)")


def is_exception_check(val) -> bool:
    """`key`, or `reconciles_with:<against>` (one reconciles_with entry:
    its table name or .sql path, as written there)."""
    if val == "key":
        return True
    if isinstance(val, str) and val.startswith("reconciles_with:"):
        return is_reconcile_against(val.split(":", 1)[1])
    return False


def validate_exceptions(raw, path: str, contract: bool) -> list[dict]:
    """`exceptions:` items, each {check (contracts only), files (optional),
    reason, expires}. Returns them normalized (expires as YYYY-MM-DD,
    files with `/`)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{path}: exceptions must be a list of mappings "
                         "(check, files, reason, expires)")
    out = []
    for i, item in enumerate(raw):
        where = f"{path}: exceptions[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{where} must be a mapping (check, files, "
                             "reason, expires)")
        unknown = set(item) - EXCEPTION_KEYS
        if unknown:
            raise ValueError(f"{where} has unknown keys {sorted(unknown)}")
        check = item.get("check")
        if contract:
            if check is None:
                raise ValueError(f"{where}: check is required (key: the "
                                 "contract's key as the grain)")
            if not is_exception_check(check):
                raise ValueError(f"{where}: unknown check {check!r} (a "
                                 "contract's exception covers key, or "
                                 "reconciles_with:<against> for one "
                                 "reconciles_with entry)")
        elif check is not None:
            raise ValueError(f"{where}: a metric's exception takes no check "
                             "(it covers the metric's comparison)")
        reason = item.get("reason")
        if not _non_empty_str(reason):
            raise ValueError(f"{where}: reason is required (who approved it "
                             "and why)")
        entry = {"reason": reason.strip(),
                 "expires": parse_expires(item.get("expires"), where)}
        if contract:
            entry["check"] = check
        files = item.get("files")
        if files is not None:
            if not isinstance(files, list) or not files:
                raise ValueError(f"{where}: files must be a non-empty list of "
                                 "paths (leave it out to cover every file)")
            for f in files:
                if not isinstance(f, str) or not _is_safe_rel_path(f):
                    raise ValueError(
                        f"{where}: files entry {f!r} must be a path relative "
                        "to the project, inside it")
                if any(ch in f for ch in "*?["):
                    raise ValueError(f"{where}: files entry {f!r} must name "
                                     "one file (no wildcards)")
            entry["files"] = [_norm_rel(f) for f in files]
        out.append(entry)
    return out


# -- Metrics (metrics/*.yaml) -------------------------------------------------

def _check_boolean_structure(node: exp.Expression, path: str,
                             field_name: str) -> None:
    """Verify `node` is a valid boolean filter tree where every leaf is an
    comparison/predicate (never a bare Column, bare Boolean, or bare Literal)."""
    ntype = type(node)
    if ntype is exp.Paren:
        _check_boolean_structure(node.this, path, field_name)
        return
    if ntype is exp.Not:
        _check_boolean_structure(node.this, path, field_name)
        return
    if ntype in (exp.And, exp.Or):
        _check_boolean_structure(node.this, path, field_name)
        _check_boolean_structure(node.expression, path, field_name)
        return
    if ntype in _PREDICATE_NODES:
        return
    if ntype is exp.Column:
        raise ValueError(
            f"{path}: {field_name}.where bare column {node.sql()!r} is not "
            "allowed as a condition; use an explicit comparison (e.g. "
            f"`{node.sql()} = TRUE` or `{node.sql()} IS TRUE`)")
    if ntype is exp.Boolean:
        raise ValueError(
            f"{path}: {field_name}.where boolean literal {node.sql()!r} is "
            "only allowed on the right side of a comparison or IS")
    raise ValueError(
        f"{path}: {field_name}.where must be a filter predicate, not "
        f"{ntype.__name__}")


def validate_metric_where(where_str: str, path: str, field_name: str,
                          allowed_columns: set[str] | None = None) -> list[str]:
    """Validate a metric `where` clause against the exact-type AST allowlist.

    Returns the sorted list of column names referenced in `where_str`.
    Raises ValueError on any disallowed syntax, function call, subquery,
    table qualifier, SQL comment, bare column/boolean, or unknown column.

    NOTE FOR PR B: Metric SQL must be built from the parsed sqlglot AST tree
    with every identifier quoted, never by splicing the raw `where_str` text.
    """
    if not _non_empty_str(where_str):
        raise ValueError(f"{path}: {field_name}.where must be a non-empty string")
    try:
        stmts = [s for s in sqlglot.parse(where_str) if s is not None]
    except Exception as exc:
        raise ValueError(
            f"{path}: {field_name}.where could not parse as a filter "
            f"condition: {exc}") from None
    if len(stmts) != 1:
        raise ValueError(
            f"{path}: {field_name}.where must be a single filter condition "
            "(no ';' or multiple statements)")
    try:
        node = sqlglot.parse_one(where_str, into=exp.Condition)
    except Exception as exc:
        raise ValueError(
            f"{path}: {field_name}.where could not parse as a filter "
            f"condition: {exc}") from None
    if node is None:
        raise ValueError(
            f"{path}: {field_name}.where could not parse as a filter condition")

    nodes = list(node.walk())
    for sub in nodes:
        ntype = type(sub)
        if getattr(sub, "comments", None):
            raise ValueError(
                f"{path}: {field_name}.where must not contain SQL comments")
        if ntype is exp.In and (
                sub.args.get("query") is not None
                or sub.args.get("field") is not None):
            raise ValueError(
                f"{path}: {field_name}.where IN (...) must use a literal "
                "list, not a subquery")
        if ntype not in ALLOWED_WHERE_NODES:
            raise ValueError(
                f"{path}: {field_name}.where contains disallowed expression "
                f"{ntype.__name__} (only comparisons, AND/OR/NOT, IN, "
                "BETWEEN, IS NULL, and LIKE are allowed)")
        if ntype is exp.Neg:
            if (type(sub.this) is not exp.Literal
                    or sub.this.is_string):
                raise ValueError(
                    f"{path}: {field_name}.where unary '-' is only allowed "
                    "on numeric literals")

    _check_boolean_structure(node, path, field_name)

    referenced_cols: set[str] = set()
    for sub in nodes:
        ntype = type(sub)
        if ntype is exp.Column:
            if sub.table or sub.db or sub.catalog:
                raise ValueError(
                    f"{path}: {field_name}.where column {sub.sql()!r} must "
                    "not be table-qualified")
            col_name = sub.name
            if not is_valid_ident(col_name):
                raise ValueError(
                    f"{path}: {field_name}.where column {col_name!r} must "
                    "be a plain column identifier")
            referenced_cols.add(col_name)
        elif ntype is exp.Boolean:
            parent = sub.parent
            if not (type(parent) in (exp.EQ, exp.NEQ, exp.Is)
                    and parent.expression is sub
                    and type(parent.this) is exp.Column):
                raise ValueError(
                    f"{path}: {field_name}.where boolean literal "
                    f"{sub.sql()!r} is only allowed as the right side of a "
                    "column comparison or IS")
        elif ntype in (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE):
            if (type(sub.this) is not exp.Column
                    and type(sub.expression) is not exp.Column):
                raise ValueError(
                    f"{path}: {field_name}.where comparison {sub.sql()!r} "
                    "must reference a column")
        elif ntype is exp.Between:
            if type(sub.this) is not exp.Column:
                raise ValueError(
                    f"{path}: {field_name}.where BETWEEN left side must be "
                    "a column")
        elif ntype is exp.Is:
            if type(sub.this) is not exp.Column:
                raise ValueError(
                    f"{path}: {field_name}.where IS left side must be "
                    "a column")
            if type(sub.expression) not in (exp.Null, exp.Boolean):
                raise ValueError(
                    f"{path}: {field_name}.where IS right side must be "
                    "NULL, TRUE, or FALSE")
        elif ntype is exp.In:
            if type(sub.this) is not exp.Column:
                raise ValueError(
                    f"{path}: {field_name}.where IN left side must be "
                    "a column")
            exprs = sub.expressions
            if not exprs:
                raise ValueError(
                    f"{path}: {field_name}.where IN (...) list must not be empty")
            for item in exprs:
                if type(item) is exp.Literal:
                    continue
                if (type(item) is exp.Neg
                        and type(item.this) is exp.Literal
                        and not item.this.is_string):
                    continue
                raise ValueError(
                    f"{path}: {field_name}.where IN (...) items must be "
                    f"literals (got {type(item).__name__})")
        elif ntype in (exp.Like, exp.ILike):
            if type(sub.this) is not exp.Column:
                raise ValueError(
                    f"{path}: {field_name}.where LIKE left side must be a "
                    "column")
            if (type(sub.expression) is not exp.Literal
                    or not sub.expression.is_string):
                raise ValueError(
                    f"{path}: {field_name}.where LIKE pattern must be a "
                    "string literal")
            esc = sub.args.get("escape")
            if esc is not None and (
                    type(esc) is not exp.Literal or not esc.is_string):
                raise ValueError(
                    f"{path}: {field_name}.where LIKE ESCAPE must be a "
                    "string literal")

    if not referenced_cols:
        raise ValueError(
            f"{path}: {field_name}.where must reference at least one column")
    if allowed_columns is not None:
        unknown = sorted(c for c in referenced_cols if c not in allowed_columns)
        if unknown:
            raise ValueError(
                f"{path}: {field_name}.where references unknown "
                f"column{'s' if len(unknown) > 1 else ''} "
                f"{', '.join(unknown)}")
    return sorted(referenced_cols)


def _validate_measure_block(block, field_name: str,
                            allowed_columns: set[str] | None,
                            path: str) -> list[str]:
    if not isinstance(block, dict):
        raise ValueError(f"{path}: {field_name} must be a mapping")
    unknown = set(block) - MEASURE_KEYS
    if unknown:
        raise ValueError(
            f"{path}: {field_name} has unknown keys {sorted(unknown)}")
    agg = block.get("agg")
    if agg not in METRIC_AGGS:
        raise ValueError(
            f"{path}: {field_name}.agg must be one of {list(METRIC_AGGS)}")
    col = block.get("column")
    if not _non_empty_str(col):
        raise ValueError(
            f"{path}: {field_name}.column must be a non-empty string")
    if col == "*":
        if agg != "count":
            raise ValueError(
                f"{path}: {field_name}.column '*' is only valid when agg is "
                "'count'")
    elif not is_valid_ident(col):
        raise ValueError(
            f"{path}: {field_name}.column ({col!r}) must be a plain column "
            "identifier")
    cols_used: set[str] = set()
    if col != "*":
        cols_used.add(col)
        if allowed_columns is not None and col not in allowed_columns:
            raise ValueError(
                f"{path}: {field_name}.column {col!r} is not in dataset columns")
    where_str = block.get("where")
    if where_str is not None:
        where_cols = validate_metric_where(
            where_str, path, field_name, allowed_columns=allowed_columns)
        cols_used.update(where_cols)
    return sorted(cols_used)


def validate_metric(raw: dict, path: str,
                    allowed_columns: set[str] | None = None) -> dict:
    """Validate a metric v1 dictionary."""
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    unknown = set(raw) - METRIC_V1_TOP_KEYS
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    version = raw.get("version", 1)
    if isinstance(version, bool) or version != 1:
        raise ValueError(f"{path}: version must be 1")
    metric_name = raw.get("metric")
    if not is_valid_ident(metric_name):
        raise ValueError(
            f"{path}: metric ({metric_name!r}) must be a plain identifier")
    dataset = raw.get("dataset")
    if not is_valid_dotted_ident(dataset):
        raise ValueError(
            f"{path}: dataset ({dataset!r}) must be a plain table or "
            "schema.table identifier")
    kind = raw.get("kind")
    if kind not in METRIC_KINDS:
        raise ValueError(
            f"{path}: kind must be one of {list(METRIC_KINDS)}")

    for opt_str in ("meaning", "owner"):
        val = raw.get(opt_str)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"{path}: {opt_str} must be a string or null")

    unit = raw.get("unit")
    if unit is not None and unit not in ALL_UNITS:
        raise ValueError(
            f"{path}: unit must be one of {list(ALL_UNITS)}")

    grain = raw.get("grain")
    if grain is not None:
        if isinstance(grain, str):
            if not grain.strip():
                raise ValueError(f"{path}: grain must not be an empty string")
        elif isinstance(grain, list):
            if not grain or not all(is_valid_ident(g) for g in grain):
                raise ValueError(
                    f"{path}: grain list must contain plain column identifiers")
        else:
            raise ValueError(
                f"{path}: grain must be a string, list of column identifiers, "
                "or null")

    if kind == "ratio":
        if "measure" in raw:
            raise ValueError(
                f"{path}: kind 'ratio' uses numerator and denominator, "
                "not measure")
        if "numerator" not in raw or "denominator" not in raw:
            raise ValueError(
                f"{path}: kind 'ratio' requires both numerator and denominator")
        _validate_measure_block(
            raw["numerator"], "numerator", allowed_columns, path)
        _validate_measure_block(
            raw["denominator"], "denominator", allowed_columns, path)
    else:
        if "numerator" in raw or "denominator" in raw:
            raise ValueError(
                f"{path}: kind 'simple' uses measure, not numerator/"
                "denominator")
        if "measure" not in raw:
            raise ValueError(f"{path}: kind 'simple' requires measure")
        _validate_measure_block(
            raw["measure"], "measure", allowed_columns, path)
    exceptions = validate_exceptions(raw.get("exceptions"), path,
                                     contract=False)

    out = dict(raw)
    out["version"] = 1
    if "exceptions" in raw:
        out["exceptions"] = exceptions
    return out


def load_metric(path: str,
                allowed_columns: set[str] | None = None) -> dict:
    try:
        with PR.open_text(path) as handle:
            raw = yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise ValueError(f"{path}: not valid YAML: {_yaml_problem(exc)}") \
            from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path}: cannot read file: {exc}") from None
    except ValueError as exc:                       # a date such as 2024-02-30
        raise ValueError(f"{path}: not valid YAML: {exc}") from None
    return validate_metric(raw, path, allowed_columns=allowed_columns)


def check_contract_bases(contract: dict, declared_bases: dict,
                         rel_path: str) -> list[str]:
    """Verify every `location.base` and `columns.<col>.relative_to` in a v2
    contract exists in `declared_bases` (from DATA.md tq-config `bases:`)."""
    problems: list[str] = []
    if contract.get("version") != 2:
        return problems
    loc = contract.get("location")
    if isinstance(loc, dict):
        base = loc.get("base")
        if base and base not in declared_bases:
            problems.append(
                f"{rel_path}: location.base references undeclared base "
                f"{base!r} (declare it under `bases:` in DATA.md tq-config)")
    for col_name, spec in (contract.get("columns") or {}).items():
        if not isinstance(spec, dict):
            continue
        rel_to = spec.get("relative_to")
        if rel_to and rel_to not in declared_bases:
            problems.append(
                f"{rel_path}: columns.{col_name}.relative_to references "
                f"undeclared base {rel_to!r} (declare it under `bases:` "
                "in DATA.md tq-config)")
    return problems


def check_contract_connection(contract: dict, declared: dict,
                              rel_path: str) -> list[str]:
    """`location.connection` in a v2 contract must name a connection in
    DATA.md tq-config `connections:`."""
    if contract.get("version") != 2:
        return []
    loc = contract.get("location")
    conn = loc.get("connection") if isinstance(loc, dict) else None
    if conn and conn not in (declared or {}):
        return [f"{rel_path}: location.connection references undeclared "
                f"connection {conn!r} (declare it under `connections:` in "
                "DATA.md tq-config)"]
    return []


def load_metrics_reporting(
    root: str,
    contracts: dict[str, dict] | None = None,
    match_fn=None,
    sources: dict | None = None,
) -> tuple[dict[str, dict], list[str]]:
    """({lower(metric): metric_dict}, [problem, ...]) for metrics/*.yaml.
    `sources`, when given, is filled with {lower(metric): "metrics/<file>"}."""
    out: dict[str, dict] = {}
    seen_files: dict[str, str] = {} if sources is None else sources
    problems: list[str] = []
    mdir = os.path.join(root, "metrics")
    if not os.path.isdir(mdir):
        return out, problems
    for name in sorted(os.listdir(mdir)):
        if not name.lower().endswith((".yaml", ".yml")):
            continue
        full_path = os.path.join(mdir, name)
        rel_path = f"metrics/{name}"
        try:
            metric = load_metric(full_path)
        except (OSError, ValueError) as exc:
            problems.append(str(exc).replace(mdir + os.sep, "metrics/"))
            continue
        if contracts is not None:
            m_problems = check_metric_against_contracts(
                metric, contracts, rel_path, match_fn=match_fn)
            if m_problems:
                problems.extend(m_problems)
                continue
        m_key = metric["metric"].lower()
        if m_key in seen_files:
            prev = seen_files[m_key]
            problems.append(
                f"{rel_path}: duplicate metric {metric['metric']!r} "
                f"(already defined in {prev})")
            continue
        seen_files[m_key] = rel_path
        out[m_key] = metric
    return out, problems


def check_metric_against_contracts(
    metric: dict,
    contracts: dict[str, dict],
    rel_path: str,
    match_fn=None,
) -> list[str]:
    """Cross-file validation of one loaded metric against project contracts."""
    problems: list[str] = []
    ds = metric["dataset"]
    key = (match_fn(ds, contracts) if match_fn is not None
           else (ds.lower() if ds.lower() in contracts else None))
    if key is None:
        problems.append(
            f"{rel_path}: dataset {ds!r} has no contract in contracts/")
        return problems
    contract = contracts[key]
    cols = contract.get("columns")
    if isinstance(cols, dict) and cols:
        allowed = set(cols.keys())
        try:
            validate_metric(
                {k: v for k, v in metric.items() if not k.startswith("_")},
                rel_path,
                allowed_columns=allowed,
            )
        except ValueError as exc:
            problems.append(str(exc))
    return problems


_PII_WORD = re.compile(r"(?:^|[^a-z0-9])pii(?:$|[^a-z0-9])")
_PII_ALL = frozenset({"all", "any", "*"})
_PII_YES = _PII_ALL | {"true", "yes", "y", "on", "1"}
# In a contract that is fine otherwise, `piiri` (Finnish: district) isn't `pii`.
_PII_MENTION = re.compile(r"PII|[Pp][Ii][Ii](?![a-z])")
# Keys whose values are data, names or notes, not marks on a column.
_PII_ELSEWHERE = frozenset({
    "allowed_values", "values", "keys", "key", "table", "dataset", "grain",
    "partition_key", "quirks", "exceptions", "description", "notes",
    "built_by", "reconciles_with"})
_PII_NOT = re.compile(r"(?:^|_)(?:no|non|not|without|safe|free)(?:$|_)")
_PII_NO = frozenset({"", "false", "no", "n", "off", "0", "none", "null"})
_PII_SAYS_NO = _PII_NO | {"~"}
# A column whose name YAML reads as a word of its own: `[No]` is `[False]`.
_YAML_WORDS = {"true": ("yes", "on"), "false": ("no", "off"), "none": ("null", "~")}
# In a contract with a mistake: keys whose text is a name, data or a note.
_PII_NO_MARK = _PII_ELSEWHERE | {
    "relation", "connection", "path", "base", "database", "meaning", "reason",
    "inferred_from"}


def pii_marks(contract) -> tuple[frozenset[str], bool]:
    """(lowercased names of the columns a contract marks `pii`, whether it
    also has a mark that names no column).

    Read from the file's own data, so it works for a contract that isn't
    valid too: one mistake in a file must not show the columns it marks. At
    the top, `pii` holds names: a list, one or more words, a map. Below a
    column, `pii: true` (or `tags: [pii]`, `is_pii: true`) marks it. In
    doubt a name counts: a mark too many hides a value, one too few shows
    it."""
    names: set[str] = set()
    unclear = False

    def add(text: str) -> None:
        names.add(text.lower())     # as written: a name can end in a space
        for part in {text, *re.split(r"[,;\s]+", text)}:
            part = part.strip().strip("`\"'[]").lower()
            if part:
                names.update((part, part.rpartition(".")[2] or part,
                              *_YAML_WORDS.get(part, ())))

    def named(value, inside: bool = False) -> None:
        """What stands under a `pii` key that holds names. `inside` a list
        or a map, `y` is a name (`pii: [x, y]`), not a yes."""
        nonlocal unclear
        if isinstance(value, str):
            word = value.strip().lower()
            if word in (_PII_ALL if inside else _PII_YES):
                unclear = True
            elif word not in _PII_NO:
                add(value)
        elif isinstance(value, dict):
            under = [v for k, v in value.items() if str(k).strip().lower() in (
                "column", "columns", "field", "fields")]
            if under:      # {column: email, masking: hash}
                for v in under:
                    named(v, True)
                return
            for k, v in value.items():
                if v is not False:
                    add(str(k))
                if isinstance(v, str) and str(k).strip().lower() != "name" and (
                        len(v.split()) > 1 or v.strip().lower() in _PII_YES):
                    continue                # {email: hash by id}
                if isinstance(v, (str, list, dict)):
                    named(v, True)
        elif isinstance(value, (list, tuple)):
            for v in value:     # in a list, `no` can only be a name
                if v is None or v is False or (
                        isinstance(v, str) and v.strip().lower() in _PII_NO):
                    add(str(v))
                else:
                    named(v, True)
        elif value is not None and value is not False:
            unclear = True

    def marked(path: list[str]) -> None:
        nonlocal unclear
        if len(path) < 2:     # nothing between the top of the file and the mark
            unclear = True
        for part in path[1:]:     # `people.shade`, or a name in quotes
            bare = part.replace('"', "").replace("`", "").strip()
            names.update((part, bare, bare.rpartition(".")[2] or bare,
                          *_YAML_WORDS.get(bare, ())))

    def called(spec: dict) -> list[str]:
        """The names a column's own entry gives it: `name` may be a label
        and `column` the column, so both count."""
        return [str(spec[k]).lower() for k in ("name", "column")
                if spec.get(k) is not None
                and not isinstance(spec[k], (dict, list))]

    def says_pii(word: str) -> bool:
        return bool(_PII_WORD.search(word.replace("_", " "))) and not (
            _PII_NOT.search(word.replace("-", "_").replace(" ", "_")))

    def walk(node: dict, path: list[str]) -> None:
        for key, value in node.items():
            raw = str(key).lower()
            word = raw.strip()
            text = value.strip().lower() if isinstance(value, str) else value
            if not path and word in ("contract", "contracts"):
                for one in value if isinstance(value, list) else [value]:
                    if isinstance(one, dict) and one is not node:
                        walk(one, [])
            elif word == "pii" and not path:
                named(value)
            elif word in _PII_ELSEWHERE and [p.strip() for p in path[-1:]] != ["columns"]:
                # ... unless it is a column of that name, in a file that isn't
                # valid: `colums: {notes: {pii: true}}`.
                if isinstance(value, dict) and any(
                        str(k).strip().lower() == "pii" and (
                            v is True or str(v).strip().lower() == "true")
                        for k, v in value.items()):
                    names.update([*path[1:], raw, word])
            elif word == "pii" and isinstance(value, dict):   # a column's name
                walk(value, [*path, word])
            elif word == "pii" and isinstance(value, list):
                named(value)
            elif word == "pii":
                if text is not None and text is not False and text not in _PII_NO:
                    marked(path)
            elif says_pii(word) and isinstance(value, list):    # pii_columns: [email]
                named(value)
            elif says_pii(word) and (value is True or text in ("true", "yes")):
                marked(path)                                    # is_pii: true
            elif text == "pii" or isinstance(value, list) and any(
                    isinstance(v, str) and v.strip().lower() == "pii" for v in value):
                # `shade: pii`, or `tags: [pii]` under shade
                marked([*path, raw] if text == "pii" else path)
            elif isinstance(value, dict) and len(path) < 12:
                walk(value, [*path, raw, *(called(value) if path else [])])
            elif isinstance(value, list) and len(path) < 12:
                for one in value:    # `columns` written as a list
                    if isinstance(one, dict):
                        walk(one, [*path, raw, *called(one)])
    if isinstance(contract, dict):
        walk(contract, [])
    return frozenset(names), unclear


def dataset_names(contract: dict) -> set[str]:
    """Every name a contract's table may go by in a query, lowercased:
    `table`, `dataset` and `location.relation`, with and without what
    stands before each dot (`main.person` and `person`)."""
    loc = contract.get("location")
    out: set[str] = set()
    for value in (contract.get("table"), contract.get("dataset"),
                  loc.get("relation") if isinstance(loc, dict) else None):
        if isinstance(value, str) and value.strip():
            parts = value.strip().lower().replace('"', "").replace("`", "").split(".")
            out.update(".".join(parts[n:]) for n in range(len(parts)))
    return out - {""}


def mentions_pii(node: yaml.Node | None) -> bool:
    """Whether a contract that isn't valid says anything about personal
    columns. No guess at what: a mistake can be anywhere, also in the line
    that says which table or column is meant. Read from the YAML nodes, where
    a key written twice is still there twice. Names, data and notes that
    happen to hold the word don't count, nor does a written no (`pii: false`);
    `pii: null` below the top, or `pii:` with nothing after it, does: in `{type: string, pii:true}` the
    missing space makes it a key."""
    seen: set[int] = set()

    def word(text: str) -> bool:
        return "pii" in text.lower()

    def is_note(n) -> bool:      # text, or a list of it, and not just `pii`
        parts = n.value if isinstance(n, yaml.SequenceNode) else [n]
        return all(isinstance(v, yaml.ScalarNode)
                   and v.value.strip().lower() != "pii" for v in parts)

    def says_no(n, top: bool) -> bool:
        if isinstance(n, yaml.ScalarNode):
            text = n.value.strip().lower()
            return bool(text) and text in _PII_SAYS_NO and (
                top or text not in ("null", "~"))
        return not n.value

    def walk(n, names_columns: bool = False) -> bool:
        if n is None or id(n) in seen:
            return False
        seen.add(id(n))
        if isinstance(n, yaml.ScalarNode):
            return word(n.value)
        if isinstance(n, yaml.SequenceNode):
            return any([walk(v) for v in n.value])
        for key, value in n.value:
            name = key.value if isinstance(key, yaml.ScalarNode) else None
            if name is None:
                if walk(key) or walk(value):
                    return True
            elif word(name):
                if not says_no(value, n is node):
                    return True
            elif (not names_columns and name.strip().lower() in _PII_NO_MARK
                  and is_note(value)):
                continue
            elif walk(value, name.strip().lower().startswith("col")):
                return True
        return False
    return walk(node)


def unclear_mark(raw: dict) -> str | None:
    """Why a version 1 contract's marks can't be relied on, or None. Its
    `columns` can be anything, so `shade: string, pii` is valid; whether
    that is a mark isn't for this code to guess."""
    if pii_marks({"pii": raw.get("pii")})[1]:
        return "pii must be a list of column names"
    cols = raw.get("columns")
    if cols is None or "pii" not in str(cols).lower():
        return None
    listed = pii_marks({"pii": raw.get("pii")})[0]

    def no_none(v):      # `{string, pii}`: a key with nothing after it
        if isinstance(v, dict):
            return {str(k): no_none(x) for k, x in v.items()}
        return [no_none(x) for x in v] if isinstance(v, list) else (
            "" if v is None else str(v))
    if isinstance(cols, dict):
        entries = [(str(c), v, {"columns": {c: v}}) for c, v in cols.items()]
    elif isinstance(cols, list):
        entries = []
        for v in cols:
            if not isinstance(v, dict):
                if not re.fullmatch(r"\w+", str(v)) or str(v).lower() == "pii":
                    entries.append((str(v), v, {"columns": [v]}))
            elif "name" in v or "column" in v:
                entries.append((str(v.get("column") if v.get("name") is None
                                    else v["name"]),
                                {k: x for k, x in v.items() if k not in ("name", "column")},
                                {"columns": [v]}))
            elif len(v) == 1 or all(isinstance(x, dict) for x in v.values()):
                # `- shade: {pii: true}`
                entries += [(str(c), x, {"columns": {c: x}}) for c, x in v.items()]
            else:      # `- {field: shade, class: pii}`: which key is the name?
                entries.append((str(next(iter(v.values()), "")), v, {"columns": [v]}))
    else:
        entries = [("columns", cols, {"columns": cols})]
    for name, value, alone in entries:
        says = {str(k).strip().lower(): v for k, v in value.items()} \
            if isinstance(value, dict) else {}
        if says.get("pii") is False or name.lower() in listed:
            continue
        marks, unclear = pii_marks(alone)
        if unclear or name.lower() not in marks and _PII_MENTION.search(
                str(value)) and mentions_pii(
                yaml.compose(yaml.safe_dump({"type": no_none(value)}),
                             yaml.SafeLoader)):
            how = ("write `pii: true` or `pii: false` under the column, or "
                   "list it in `pii:` at the top")
            if value is cols or not isinstance(cols, dict) and (
                    not says or value in cols):
                how = ("write `pii: true` or `pii: false` under each column: "
                       "`columns: {name: {type: string, pii: true}}`")
                name = name if value is cols else str(value)
            return f"columns: {name[:60]!r} mentions pii, but not as a mark: {how}"
    return None


def repeated_key(node: yaml.Node | None) -> tuple[str, int] | None:
    """(key, line) of the first key a mapping holds twice. YAML keeps only
    the last, without a word."""
    todo, seen = [node], set()
    while todo:
        n = todo.pop()
        if n is None or id(n) in seen or isinstance(n, yaml.ScalarNode):
            continue
        seen.add(id(n))
        if isinstance(n, yaml.MappingNode):
            keys: set[tuple[str, str]] = set()
            for key, value in n.value:
                if isinstance(key, yaml.ScalarNode) and key.value != "<<":
                    one = (key.tag, key.value)
                    if one in keys:
                        return key.value, key.start_mark.line + 1
                    keys.add(one)
            todo += [x for pair in reversed(n.value) for x in reversed(pair)]
        else:
            todo += reversed(n.value)
    return None
