"""MySQL, read-only three times over:

1. **The user.** On every connect, `check_role_readonly` reads the user's
   grants from MySQL itself (`SHOW GRANTS`) on its own throwaway
   connection (never the one used for queries), once with no role active and
   once with every role it holds active (`SET ROLE ALL`: default, other
   granted, mandatory, and roles granted to those roles). Anything beyond
   reading is refused unless the person's own config allows it for this
   project and connection (`allow_write_role` in
   ~/.config/truequery/config.yaml; DATA.md can't); a grant line TrueQuery
   can't read is refused too.
2. **The session.** `transaction_read_only`, no autocommit, every query in
   a read-only transaction that is rolled back, a per-query
   `max_execution_time`, lock timeouts, and the driver without
   multi-statements or `LOAD DATA LOCAL`. A query still running past its
   time is stopped with `KILL QUERY` from a second connection.
3. **The query.** `sql_gate.check_readonly` lets only one SELECT through,
   before anything reaches the server, and the server gets the gate's
   comment-free text (`sql_gate.text_to_run`).

Errors are `errors.scrub`bed (the error number stays; values go). The
driver, PyMySQL, is imported only here, and only when a connection is
opened.
"""

from __future__ import annotations

import contextlib
import hashlib
import math
import re
import threading
import time
from urllib.parse import parse_qsl, unquote, urlsplit

from truequery.adapters import errors
from truequery.adapters.base import (
    ColumnMeta, DryRunEstimate, QueryResult, RoleCheckResult, TableMeta)
from truequery.adapters.catalog import CatalogDetails, ForeignKey
from truequery.adapters.sql_gate import check_readonly, text_to_run
from truequery.adapters.sqlite import check_limits

INSTALL_HINT = 'MySQL needs the driver. Run: pip install "truequery[mysql]"'
DEFAULT_TIMEOUT_MS = 15_000
LOCK_WAIT_S = 2
CONNECT_TIMEOUT_S = 10
# Past the server's own cap, the watchdog stops the query from a second
# connection; past the socket's, the client gives up on the connection.
KILL_GRACE_S = 2.0
SOCKET_GRACE_S = 30.0

SYSTEM_SCHEMAS = ("mysql", "information_schema", "performance_schema", "sys")
_SYSTEM_SQL = "('mysql', 'information_schema', 'performance_schema', 'sys')"

# MySQL error numbers.
ER_QUERY_TIMEOUT = 3024       # max_execution_time reached
ER_QUERY_INTERRUPTED = 1317   # KILL QUERY
CR_SERVER_LOST = (2013, 2006)  # the client's socket timed out, or gone

# sql_mode flags that change how the server reads strings and quotes. The
# gate reads text the default way, so the session drops these.
_LEXER_MODES = {"ANSI_QUOTES", "NO_BACKSLASH_ESCAPES", "ANSI"}

_DSN_KEYS = ("ssl_ca", "ssl_cert", "ssl_key", "ssl_verify_cert",
             "ssl_verify_identity", "ssl_disabled", "unix_socket", "charset")
_BOOL_KEYS = ("ssl_verify_cert", "ssl_verify_identity", "ssl_disabled")

_INTEGER = {"tinyint", "smallint", "mediumint", "int", "integer", "bigint",
            "year"}
_NUMBER = {"decimal", "numeric", "float", "double", "real"}

# -- privileges ----------------------------------------------------------------
# Reading, and nothing else: accepted. Every other privilege is refused,
# including ones TrueQuery doesn't know (fail closed).
READ_PRIVILEGES = frozenset({
    "SELECT",          # read rows
    "USAGE",           # no privilege at all
    "SHOW VIEW",       # read a view's definition
    "SHOW DATABASES",  # list database names
    "SHOW_ROUTINE",    # read routine definitions
    "REFERENCES",      # name a table in a foreign key: needs CREATE or
                       # ALTER elsewhere to have any effect, refused there
})
_DATA = ("INSERT", "UPDATE", "DELETE")
_STRUCTURE = ("CREATE", "DROP", "ALTER", "INDEX", "CREATE VIEW",
              "CREATE ROUTINE", "ALTER ROUTINE", "CREATE TABLESPACE")
# (privileges, what the user can do with them), in the order shown.
_SPECIAL = (
    (("FILE",), "it can read and write files on the database server (FILE)"),
    (("CREATE TEMPORARY TABLES",),
     "it can create and fill temporary tables (CREATE TEMPORARY TABLES), "
     "which a read-only transaction still allows"),
    (("EXECUTE",),
     "it can run stored procedures and functions (EXECUTE), which can "
     "change data with their definer's rights"),
    (("LOCK TABLES",), "it can lock tables (LOCK TABLES)"),
    (("PROCESS",),
     "it can see every session's running statements (PROCESS)"),
    (("TRIGGER", "EVENT"),
     "it can create triggers or scheduled events (TRIGGER, EVENT), which "
     "run statements later"),
    (("SUPER",), "it has the SUPER privilege, so it can change the server"),
)
# Reading the server's own databases is more than reading data: password
# hashes (mysql.user) and other sessions' statements with their values
# (performance_schema, sys). Refused at global level (*.*) and on them.
SERVER_DATABASES = ("mysql", "performance_schema", "sys")

_PLAIN_WORD = re.compile(r"[A-Z][A-Z_ ]{0,60}")


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def tls_params(params: dict) -> dict:
    """PyMySQL checks the server's certificate only when told to: `ssl_ca`
    alone sets no check. With `ssl_ca`, ask for the check of the
    certificate and of the host name it's for, unless the connection
    string sets them (ssl_verify_cert, ssl_verify_identity)."""
    out = dict(params)
    if out.get("ssl_ca") and not out.get("ssl_disabled"):
        out.setdefault("ssl_verify_cert", True)
        # The host name only for a remote host: nothing on a socket or
        # loopback can pose as the server, and MySQL's auto-generated
        # certificates name no host.
        if out["ssl_verify_cert"] is not False and not _is_local(out):
            out.setdefault("ssl_verify_identity", True)
    return out


# OpenSSL's X509_V_ERR_HOSTNAME_MISMATCH and X509_V_ERR_IP_ADDRESS_MISMATCH.
_NAME_MISMATCH = (62, 64)


def _host_mismatch_hint(exc: BaseException) -> str:
    """When the certificate checked out but names another host: say so,
    and how to connect anyway (PyMySQL wraps the ssl error)."""
    seen = exc
    for _ in range(4):
        if seen is None:
            break
        if getattr(seen, "verify_code", None) in _NAME_MISMATCH:
            return (". The server's certificate isn't issued for the host "
                    "name in the connection string (MySQL's auto-generated "
                    "certificates name no host): connect by the name the "
                    "certificate names, or add the option "
                    "ssl_verify_identity=false to the connection string "
                    "(TrueQuery then warns on every connection)")
        seen = (getattr(seen, "original_exception", None)
                or seen.__cause__ or seen.__context__)
    return ""


def _is_local(params: dict) -> bool:
    return bool(params.get("unix_socket")) or \
        str(params.get("host") or "").lower() in LOCAL_HOSTS


def tls_warning(name: str, params: dict, spec: dict) -> str | None:
    """One line when a connection to a remote host doesn't check the
    server's certificate; None for a local host or socket, or a checked
    certificate. Names the environment variable, never its value."""
    if _is_local(params):
        return None
    var = spec.get("dsn_env") or "the connection string's variable"
    how = (f"add the option ssl_ca=<path to the server's CA certificate> "
           f"to the connection string in {var}")
    if params.get("ssl_disabled"):
        fix = ("remove ssl_disabled" if params.get("ssl_ca") else
               f"remove ssl_disabled and {how}")
        return (f"connection {name}: TLS is off (ssl_disabled in the "
                "connection string), so the connection to this remote server "
                "isn't encrypted and the server's certificate isn't checked. "
                f"To check it, {fix}")
    if not params.get("ssl_ca"):
        return (f"connection {name}: the server's certificate isn't checked "
                "(no ssl_ca in the connection string), so another machine "
                f"could pose as the server. To check it, {how}")
    # (ssl_verify_identity=true makes PyMySQL check the certificate too)
    if params.get("ssl_verify_cert") is False \
            and params.get("ssl_verify_identity") is not True:
        return (f"connection {name}: the server's certificate isn't checked "
                "(ssl_verify_cert=false in the connection string), so "
                "another machine could pose as the server. To check it, "
                f"remove ssl_verify_cert=false from the connection string "
                f"in {var}")
    if params.get("ssl_verify_identity") is False:
        return (f"connection {name}: the server's certificate is checked "
                "but not the host name it was issued for "
                "(ssl_verify_identity=false in the connection string), so "
                "another server with a certificate from the same CA could "
                "pose as this one. To check it, remove "
                f"ssl_verify_identity=false from the connection string in "
                f"{var}")
    return None


_MARIADB_VERSION = re.compile(r"(?:5\.5\.5-)?(\d+(?:\.\d+){1,2})")


def mariadb_version(server_version: str) -> str | None:
    """The MariaDB version from the handshake's server version (`11.4.2-
    MariaDB-…`, or `5.5.5-10.11.6-MariaDB-…` before 11); None for MySQL."""
    text = str(server_version or "")
    if "mariadb" not in text.lower():
        return None
    m = _MARIADB_VERSION.match(text)
    return m.group(1) if m else "(version unknown)"


class GrantUnreadable(ValueError):
    """A SHOW GRANTS line the parser doesn't understand: refused."""


def _import_pymysql():
    try:
        import pymysql
    except ImportError:
        raise errors.DriverMissing(INSTALL_HINT) from None
    return pymysql


def logical_type(native: str) -> str:
    t = (native or "").lower().strip()
    base = re.split(r"[\s(]", t, maxsplit=1)[0]
    if t.startswith(("tinyint(1)", "bool")):
        return "boolean"
    if base in ("datetime", "timestamp"):
        return "timestamp"
    if base == "date":
        return "date"
    if base in _INTEGER:
        return "integer"
    if base in _NUMBER:
        return "number"
    return "string"


def time_zone(native: str) -> str | None:
    """MySQL stores TIMESTAMP as UTC and converts it to the session's zone,
    which this adapter sets to UTC; DATETIME has no zone."""
    return "UTC" if (native or "").lower().startswith("timestamp") else None


def _bool(value: str, key: str) -> bool:
    low = value.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise errors.AdapterError(f"the connection string's {key} must be true "
                              "or false")


def parse_dsn(dsn: str) -> dict:
    """PyMySQL's keyword arguments for `mysql://user:password@host:port/db`
    (`?ssl_ca=…&unix_socket=…` optional). Errors name a part, never a
    value."""
    try:
        parts = urlsplit(dsn.strip())
        port = parts.port
    except ValueError:
        raise errors.AdapterError(
            "the connection string isn't a URL like "
            "mysql://user:password@host:3306/database") from None
    if parts.scheme.lower() not in ("mysql", "mysql+pymysql"):
        raise errors.AdapterError(
            "the connection string must start with mysql:// (for example "
            "mysql://truequery_ro:password@host:3306/shop)")
    out: dict = {"user": unquote(parts.username or ""),
                 "password": unquote(parts.password or "")}
    db = unquote(parts.path.lstrip("/"))
    if "/" in db:
        raise errors.AdapterError("the connection string's path must be one "
                                  "database name")
    if db:
        out["database"] = db
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key not in _DSN_KEYS:
            label = key if re.fullmatch(r"[A-Za-z_]{1,40}", key) else "(a key)"
            raise errors.AdapterError(
                f"the connection string has an option TrueQuery doesn't "
                f"take: {label} (it takes {', '.join(_DSN_KEYS)})")
        out[key] = _bool(value, key) if key in _BOOL_KEYS else value
    if parts.hostname:
        out["host"] = parts.hostname
        out["port"] = port or 3306
    elif "unix_socket" not in out:
        raise errors.AdapterError("the connection string names no host")
    if not out["user"]:
        raise errors.AdapterError("the connection string names no user")
    return out


# -- SHOW GRANTS ---------------------------------------------------------------

_TOKEN = re.compile(r"""
      (?P<bq>`(?:[^`]|``)*`)
    | (?P<sq>'(?:[^'\\]|\\.|'')*')
    | (?P<dq>"(?:[^"\\]|\\.|"")*")
    | (?P<word>[A-Za-z_][A-Za-z0-9_$]*)
    | (?P<punct>[(),.*@%])
    | (?P<space>\s+)
""", re.VERBOSE)


def _tokens(line: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    while pos < len(line):
        m = _TOKEN.match(line, pos)
        if not m:
            raise GrantUnreadable("unexpected character")
        kind = m.lastgroup
        if kind != "space":
            out.append((kind, m.group()))
        pos = m.end()
    return out


def parse_grant(line: str) -> dict:
    """One SHOW GRANTS line as {kind: privileges|role|revoke|proxy,
    privileges: [names], level: global|database|table|routine, object:
    str, grant_option: bool, roles: int, admin_option: bool}. Raises
    `GrantUnreadable` for anything else."""
    toks = _tokens(line)
    if not toks or toks[0][0] != "word":
        raise GrantUnreadable("empty")
    head = toks[0][1].upper()
    if head == "REVOKE":
        return {"kind": "revoke"}  # partial revokes only take away
    if head != "GRANT":
        raise GrantUnreadable("not a GRANT")
    depth, on_at, to_at = 0, None, None
    for idx, (kind, text) in enumerate(toks):
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
        elif depth == 0 and kind == "word":
            up = text.upper()
            if up == "ON" and on_at is None and to_at is None:
                on_at = idx
            elif up == "TO" and to_at is None:
                to_at = idx
    if to_at is None or depth != 0 or to_at + 1 >= len(toks):
        raise GrantUnreadable("no TO")
    tail = " ".join(t for _, t in toks[to_at + 1:]).upper()
    if on_at is None:
        # GRANT `r`@`%`, `r2`@`%` TO `u`@`%` [WITH ADMIN OPTION]
        names = [t for k, t in toks[1:to_at] if k in ("bq", "sq", "dq", "word")]
        if not names:
            raise GrantUnreadable("no role")
        return {"kind": "role", "roles": max(1, len(names) // 2),
                "admin_option": "WITH ADMIN OPTION" in tail}
    privs, current, depth = [], [], 0
    for kind, text in toks[1:on_at]:
        if text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
        elif depth == 0 and text == ",":
            privs.append(" ".join(current).upper())
            current = []
        elif depth == 0:
            if kind != "word":
                raise GrantUnreadable("privilege")
            current.append(text)
    privs.append(" ".join(current).upper())
    if not all(privs) or not all(_PLAIN_WORD.fullmatch(p) for p in privs):
        raise GrantUnreadable("privilege")
    obj = toks[on_at + 1:to_at]
    if privs == ["PROXY"]:
        return {"kind": "proxy", "privileges": privs, "level": "global",
                "object": "", "grant_option": "WITH GRANT OPTION" in tail}
    texts = [t for _, t in obj]
    level_word = texts[0].upper() if texts and obj[0][0] == "word" else ""
    if level_word in ("PROCEDURE", "FUNCTION", "TABLE"):
        texts = texts[1:]
    joined = "".join(texts)
    if joined == "*.*" or joined == "*":
        level = "global"
    elif level_word in ("PROCEDURE", "FUNCTION"):
        level = "routine"
    elif joined.endswith(".*"):
        level = "database"
    elif "." in joined or (texts and texts[0] != "*"):
        level = "table"
    else:
        raise GrantUnreadable("object")
    return {"kind": "privileges", "privileges": privs, "level": level,
            "object": joined.lower(), "grant_option": "WITH GRANT OPTION" in tail}


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _where(objects: dict[str, set[str]]) -> str:
    """Plain words for the places a privilege holds, by count, no names."""
    if objects.get("global"):
        return "in every database"
    parts = []
    for level, word in (("database", "database"), ("table", "table"),
                        ("routine", "routine")):
        if objects.get(level):
            parts.append(_plural(len(objects[level]), word))
    return ("in " if parts and "database" in parts[0] else "on ") + \
        " and ".join(parts) if parts else "somewhere"


def describe_grants(lines: list[str]) -> dict:
    """{privilege: {level: {objects}}}, plus the flags that matter, from
    SHOW GRANTS lines. `unreadable` counts lines that couldn't be read."""
    held: dict[str, dict[str, set[str]]] = {}
    out = {"held": held, "grant_option": False, "admin_option": False,
           "proxy": False, "unreadable": 0}
    for line in lines:
        try:
            g = parse_grant(line)
        except GrantUnreadable:
            out["unreadable"] += 1
            continue
        if g["kind"] == "revoke":
            continue
        if g["kind"] == "role":
            out["admin_option"] |= g["admin_option"]
            continue
        if g["kind"] == "proxy":
            out["proxy"] = True
            out["grant_option"] |= g["grant_option"]
            continue
        out["grant_option"] |= g["grant_option"]
        for p in g["privileges"]:
            if p in ("ALL", "ALL PRIVILEGES"):
                p = "ALL PRIVILEGES"
            held.setdefault(p, {}).setdefault(g["level"], set()).add(g["object"])
    return out


def _grant_database(obj: str) -> str:
    """The database name of a grant's object (`db`.*, `db`.`t`, db.t)."""
    if obj.startswith("`"):
        name, i = [], 1
        while i < len(obj):
            if obj[i] == "`":
                if obj[i + 1:i + 2] == "`":
                    name.append("`")
                    i += 2
                    continue
                break
            name.append(obj[i])
            i += 1
        return "".join(name)
    return obj.split(".", 1)[0]


def _in_server_database(obj: str, level: str) -> bool:
    """Whether a grant's object can be one of the server's own databases.
    At database level the name is a LIKE pattern (`%`, `_`, `\\_`), as
    MySQL reads it, so `m%`.* counts."""
    db = _grant_database(obj).lower()
    if level != "database":
        return db in SERVER_DATABASES
    pattern, i = [], 0
    while i < len(db):
        ch = db[i]
        if ch == "\\" and i + 1 < len(db):
            pattern.append(re.escape(db[i + 1]))
            i += 2
            continue
        pattern.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
        i += 1
    rx = re.compile("".join(pattern), re.DOTALL)
    return any(rx.fullmatch(name) for name in SERVER_DATABASES)


def write_problems(grants: dict) -> list[str]:
    """Plain words for every privilege beyond reading, no object names."""
    held = grants["held"]
    problems: list[str] = []
    if grants["unreadable"]:
        problems.append(
            f"{_plural(grants['unreadable'], 'grant')} TrueQuery couldn't read "
            "(SHOW GRANTS), so it can't tell what the user can do")

    def merged(names) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for name in names:
            for level, objs in held.get(name, {}).items():
                out.setdefault(level, set()).update(objs)
        return out

    if "ALL PRIVILEGES" in held:
        problems.append("it has ALL PRIVILEGES "
                        + _where(held["ALL PRIVILEGES"])
                        + ", so it can change anything there")
    data = [p for p in _DATA if p in held]
    if data:
        problems.append(f"it can change data ({', '.join(data)}) "
                        + _where(merged(data)))
    struct = [p for p in _STRUCTURE if p in held]
    if struct:
        problems.append("it can create, change or drop tables, views or "
                        f"routines ({', '.join(struct)}) "
                        + _where(merged(struct)))
    for names, words in _SPECIAL:
        if any(n in held for n in names):
            problems.append(words)
    # SELECT only: SHOW_ROUTINE exists only on *.*, and REFERENCES and
    # SHOW VIEW read no rows.
    if any(level == "global" or any(_in_server_database(o, level) for o in objs)
           for level, objs in held.get("SELECT", {}).items()):
        problems.append(
            "it can read the server's own databases (SELECT on *.*, or on "
            "mysql, performance_schema or sys): password hashes and other "
            "sessions' statements")
    known = set(READ_PRIVILEGES) | {"ALL PRIVILEGES"} | set(_DATA) | \
        set(_STRUCTURE) | {n for names, _ in _SPECIAL for n in names}
    other = sorted(p for p in held if p not in known)
    if other:
        shown = ", ".join(other[:6]) + (", …" if len(other) > 6 else "")
        problems.append(f"it has administrative privileges ({shown})")
    if grants["grant_option"]:
        problems.append("it can give its privileges to other users "
                        "(WITH GRANT OPTION)")
    if grants["admin_option"]:
        problems.append("it can grant its roles to other users "
                        "(WITH ADMIN OPTION)")
    if grants["proxy"]:
        problems.append("it can act as another user (PROXY)")
    return problems


def _quote_ident(name: str) -> str:
    return "`" + str(name).replace("`", "``") + "`"


def fix_sql(databases: list[str]) -> tuple[str, ...]:
    """The statements that make a read-only user for TrueQuery."""
    lines = ["CREATE USER 'truequery_ro'@'%' IDENTIFIED BY '…';"]
    for db in (databases or ["<database>"]):
        q = db if db == "<database>" else _quote_ident(db)
        lines.append(f"GRANT SELECT, SHOW VIEW ON {q}.* TO 'truequery_ro'@'%';")
    return tuple(lines)


def _sql_mode_for_gate(mode: str) -> str:
    """The session's sql_mode without the flags that change how quotes and
    backslashes are read (the gate reads text the default way)."""
    keep = [m for m in str(mode or "").split(",")
            if m and m.upper() not in _LEXER_MODES]
    return ",".join(keep)


class MySQLAdapter:
    dialect = "mysql"

    def __init__(self, params: dict, *, connection_name: str,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS) -> None:
        check_limits(1, timeout_ms)
        pymysql = _import_pymysql()
        from pymysql.constants import CLIENT
        self._pymysql = pymysql
        self.connection_name = connection_name
        self.allow_write_role = False
        self.role: RoleCheckResult | None = None
        self._timeout_ms = int(timeout_ms)
        self._in_txn = False
        self._broken = False
        # Our own copy, for the watchdog's second connection.
        params = tls_params(params)
        self._params = dict(params)
        self.notices: tuple[str, ...] = ()
        self.server_version = ""
        kwargs = dict(params)
        kwargs.update(
            autocommit=False, local_infile=False, client_flag=0,
            connect_timeout=CONNECT_TIMEOUT_S, program_name="truequery",
            read_timeout=self._timeout_ms / 1000 + SOCKET_GRACE_S,
            write_timeout=self._timeout_ms / 1000 + SOCKET_GRACE_S,
            charset=params.get("charset") or "utf8mb4")
        try:
            self._con = pymysql.connect(**kwargs)
        except Exception as exc:  # noqa: BLE001 - driver errors are scrubbed
            raise errors.AdapterError(
                "can't connect: " + errors.scrub(exc)
                + _host_mismatch_hint(exc)) from None
        if self._con.client_flag & CLIENT.MULTI_STATEMENTS:
            self.close()
            raise errors.AdapterError(
                "the driver allows several statements per query; TrueQuery "
                "won't use it")
        # Before anything else runs on it, the role check included.
        self.server_version = self._server_version()
        maria = mariadb_version(self.server_version)
        if maria is not None:
            self.close()
            raise errors.ServerUnsupported(
                f"connection {connection_name}: the server is MariaDB {maria}, "
                "which TrueQuery doesn't support yet. Supported: MySQL 8.0 "
                "and later.")
        try:
            self._setup_session()
        except errors.AdapterError:
            self.close()
            raise
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise errors.AdapterError(
                "can't set up a read-only session: " + errors.scrub(exc)) from None

    # -- plumbing -----------------------------------------------------------

    def _server_version(self) -> str:
        """The server version from the connection's handshake (no query)."""
        try:
            return str(self._con.get_server_info() or "")
        except Exception:  # noqa: BLE001 - unknown: treated as MySQL
            return ""

    def _conn(self):
        if self._con is None or self._broken:
            raise errors.AdapterError("the connection is closed")
        return self._con

    def _setup_session(self) -> None:
        """Read-only by default for every transaction, no autocommit, UTC,
        short lock waits, the query cap, and a sql_mode the gate reads the
        same way the server does. Checked back after it's set."""
        con = self._conn()
        with con.cursor() as cur:
            cur.execute("SELECT @@SESSION.sql_mode")
            mode = _sql_mode_for_gate(cur.fetchone()[0])
            cur.execute("SET SESSION sql_mode = %s", (mode,))
            for stmt in (
                    "SET SESSION autocommit = 0",
                    "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ",
                    "SET SESSION TRANSACTION READ ONLY",
                    "SET SESSION time_zone = '+00:00'",
                    f"SET SESSION lock_wait_timeout = {LOCK_WAIT_S}",
                    f"SET SESSION innodb_lock_wait_timeout = {LOCK_WAIT_S}",
                    f"SET SESSION max_execution_time = {self._timeout_ms}",
                    "SET SESSION wait_timeout = "
                    f"{max(60, math.ceil(self._timeout_ms / 1000) * 2)}"):
                cur.execute(stmt)
            cur.execute("SELECT @@SESSION.transaction_read_only, "
                        "@@SESSION.autocommit, @@SESSION.sql_mode")
            ro, auto, mode_now = cur.fetchone()
        if int(ro) != 1 or int(auto) != 0 or any(
                m.upper() in _LEXER_MODES for m in str(mode_now).split(",")):
            raise errors.AdapterError(
                "the server didn't keep the session read-only (a read-only "
                "transaction with no autocommit), so TrueQuery won't use it")
        con.rollback()

    @staticmethod
    def _server_cap_ms(timeout_ms: int) -> int:
        """The server's own cap for one SELECT (`max_execution_time`). The
        tests replace it to prove the watchdog alone stops a query."""
        return int(timeout_ms)

    def _thread_id(self) -> int | None:
        with contextlib.suppress(Exception):
            return int(self._con.thread_id())
        return None

    def _kill(self, thread_id: int | None, what: str = "QUERY") -> bool:
        """`KILL QUERY <id>` (or `KILL <id>`) from a second connection as the
        same user: a user may always stop its own statements."""
        if not thread_id:
            return False
        try:
            con = self._side_connection("truequery-stop", timeout_s=5)
        except Exception:  # noqa: BLE001 - nothing more we can do
            return False
        try:
            with con.cursor() as cur:
                cur.execute(f"KILL {what} {int(thread_id)}")
            return True
        except Exception:  # noqa: BLE001 - it ended on its own
            return False
        finally:
            with contextlib.suppress(Exception):
                con.close()

    def _side_connection(self, program: str, *, timeout_s: float):
        """A second, short-lived connection as the same user (autocommit, no
        LOCAL INFILE, one statement per query). Never used for the user's
        queries."""
        kwargs = dict(self._params)
        kwargs.update(autocommit=True, local_infile=False, client_flag=0,
                      connect_timeout=min(CONNECT_TIMEOUT_S, timeout_s),
                      read_timeout=timeout_s, write_timeout=timeout_s,
                      program_name=program,
                      charset=self._params.get("charset") or "utf8mb4")
        return self._pymysql.connect(**kwargs)

    def _catalog(self, sql: str, params: tuple = ()) -> list[tuple]:
        """Our own catalog queries (fixed text, values as parameters), in a
        read-only transaction that is rolled back unless `transaction()`
        holds one open."""
        con = self._conn()
        try:
            with con.cursor() as cur:
                if not self._in_txn:
                    cur.execute("START TRANSACTION READ ONLY")
                cur.execute(sql, params or None)
                return list(cur.fetchall())
        except Exception as exc:  # noqa: BLE001
            raise errors.QueryFailed(errors.scrub(exc),
                                     code=errors.error_code(exc)) from None
        finally:
            self._end()

    def _end(self) -> None:
        if not self._in_txn:
            self._rollback()

    def _rollback(self) -> None:
        try:
            if self._con is not None and not self._broken:
                self._con.rollback()
        except Exception:  # noqa: BLE001 - a broken connection: nothing to undo
            self._broken = True

    @contextlib.contextmanager
    def transaction(self):
        """One read-only transaction with one consistent snapshot for a
        query and the result checks' own queries (`verify --query`): they
        all read the same rows. A failing statement doesn't end a MySQL
        transaction, so no savepoints are needed. Always rolled back."""
        con = self._conn()
        self._rollback()
        with con.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        self._in_txn = True
        try:
            yield self
        finally:
            self._in_txn = False
            self._rollback()

    # -- the interface ------------------------------------------------------

    def check_role_readonly(self) -> RoleCheckResult:
        """What this user can change, as MySQL itself answers it:
        SHOW GRANTS with no role active (its own grants), then with every
        role it holds active (`SET ROLE ALL`), which MySQL expands through
        roles granted to roles. Mandatory roles count: any session could
        turn them on.

        It runs on its own throwaway connection, closed afterwards, never on
        the connection used for queries: on MySQL 8.0, after `SET ROLE NONE`
        a user whose SELECT comes from a plain grant can lose it for the
        rest of that connection (SET ROLE ALL or DEFAULT doesn't bring it
        back; a new connection does)."""
        try:
            con = self._side_connection(
                "truequery-role-check",
                timeout_s=min(self._timeout_ms / 1000 + SOCKET_GRACE_S, 60))
        except Exception as exc:  # noqa: BLE001 - driver errors are scrubbed
            raise errors.AdapterError(
                "can't connect to read the user's grants: "
                + errors.scrub(exc)) from None

        def rows(sql: str) -> list[tuple]:
            with con.cursor() as cur:
                cur.execute(sql)
                return list(cur.fetchall())

        def grants(roles: str) -> list[str]:
            with con.cursor() as cur:
                cur.execute(f"SET ROLE {roles}")
                cur.execute("SHOW GRANTS")
                return [str(r[0]) for r in cur.fetchall()]

        try:
            rows("SELECT CURRENT_USER()")  # proves the session works
            applicable = rows("SELECT IS_DEFAULT, IS_MANDATORY "
                              "FROM information_schema.APPLICABLE_ROLES")
            # Read before any SET ROLE: on 8.0 the catalog can go empty
            # after SET ROLE NONE. Used only for the fix's GRANT lines.
            dbs = [r[0] for r in rows(
                "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
                f"WHERE SCHEMA_NAME NOT IN {_SYSTEM_SQL} "
                "ORDER BY SCHEMA_NAME = DATABASE() DESC, SCHEMA_NAME "
                "LIMIT 5")]
            own = describe_grants(grants("NONE"))
            every = describe_grants(grants("ALL"))
            problems = write_problems(own)
            through_roles = [p for p in write_problems(every)
                             if p not in problems]
        except errors.AdapterError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise errors.AdapterError(
                "can't read the user's grants (SHOW GRANTS, SET ROLE; "
                "MySQL 8.0 or later is needed): " + errors.scrub(exc)) from None
        finally:
            with contextlib.suppress(Exception):
                con.close()
        if through_roles:
            mandatory = any(str(m).upper() == "YES" for _d, m in applicable)
            how = ("its roles" if not mandatory else
                   "its roles, including the server's mandatory_roles, which "
                   "every user gets")
            problems += [f"{p}, through {how}" for p in through_roles]
        if not problems:
            return RoleCheckResult(
                read_only=True,
                how="the user has only read privileges, with or without its "
                    "roles (asked MySQL: SHOW GRANTS, SET ROLE NONE and ALL)")
        return RoleCheckResult(read_only=False,
                               how="the user can do more than read its data",
                               problems=tuple(problems), fix_sql=fix_sql(dbs))

    def dry_run(self, sql: str) -> DryRunEstimate:
        return DryRunEstimate(supported=False)

    def execute_readonly(self, sql: str, *, max_rows: int = 10_000,
                         timeout_ms: int = DEFAULT_TIMEOUT_MS,
                         max_bytes: int | None = None) -> QueryResult:
        check_limits(max_rows, timeout_ms)
        # With the server's version: a name that's a built-in only in
        # another MySQL version is refused here.
        # An unreadable version ("") gets the names every version has.
        gate = check_readonly(sql, self.dialect,
                              server_version=self.server_version or "")
        if not gate.ok:
            raise errors.QueryRefused(gate.reason)
        text = text_to_run(sql, self.dialect)
        con = self._conn()
        timeout_ms = int(timeout_ms)
        thread_id = self._thread_id()
        stopped = threading.Event()

        def stop() -> None:
            stopped.set()
            self._kill(thread_id, "QUERY")

        watchdog = threading.Timer(timeout_ms / 1000 + KILL_GRACE_S, stop)
        watchdog.daemon = True
        start = time.monotonic()
        try:
            with con.cursor() as cur:
                cur.execute("SET SESSION max_execution_time = "
                            f"{self._server_cap_ms(timeout_ms)}")
                if not self._in_txn:
                    cur.execute("START TRANSACTION READ ONLY")
            # Unbuffered: rows are read as they come, so a query with no
            # LIMIT never lands in memory whole; past the row cap the rest
            # is stopped on the server.
            cur = con.cursor(self._pymysql.cursors.SSCursor)
            watchdog.start()
            try:
                # No parameters: PyMySQL sends the text as it is.
                cur.execute(text)
                columns = tuple(d[0] for d in (cur.description or ()))
                fetched = cur.fetchmany(max_rows + 1)
                if len(fetched) > max_rows:
                    self._kill(thread_id, "QUERY")
            finally:
                try:
                    cur.close()  # reads what's left: nothing after a KILL
                except Exception as exc:  # noqa: BLE001
                    if errors.error_code(exc) != str(ER_QUERY_INTERRUPTED):
                        self._broken = True
                watchdog.cancel()
                # A stop already under way finishes before the next
                # statement, so it can't hit that one.
                if watchdog.is_alive() and watchdog is not threading.current_thread():
                    watchdog.join(10)
        except KeyboardInterrupt:
            # PyMySQL closed the socket; the server wouldn't notice until
            # the query ends.
            self._broken = True
            self._kill(thread_id, "")
            raise
        except Exception as exc:  # noqa: BLE001 - every driver error is scrubbed
            code = errors.error_code(exc)
            if code is not None and int(code) in CR_SERVER_LOST:
                # The socket gave up: the server may still be running it.
                self._broken = True
                self._kill(thread_id, "")
                raise errors.QueryTimeout(
                    f"the query ran longer than {timeout_ms} ms and was "
                    "stopped (the connection was closed)", code=code) from None
            if code in (str(ER_QUERY_TIMEOUT), str(ER_QUERY_INTERRUPTED)) or \
                    stopped.is_set():
                raise errors.QueryTimeout(
                    f"the query ran longer than {timeout_ms} ms and was "
                    "stopped", code=code) from None
            raise errors.QueryFailed(
                errors.scrub(exc, sql=sql), code=code,
                unknown=errors.unknown_name(exc, sql)) from None
        finally:
            self._end()
        duration_ms = int(round((time.monotonic() - start) * 1000))
        # A statement MySQL interrupts can still return normally (SLEEP()
        # returns 1): past the cap, the answer isn't trusted.
        if stopped.is_set() or duration_ms >= timeout_ms:
            raise errors.QueryTimeout(
                f"the query ran longer than {timeout_ms} ms and was stopped")
        truncated = len(fetched) > max_rows
        rows = tuple(tuple(r) for r in fetched[:max_rows])
        return QueryResult(
            columns=columns, rows=rows, row_count=len(rows),
            truncated=truncated, bytes_scanned=None,
            duration_ms=duration_ms,
            query_sha256=hashlib.sha256(sql.encode("utf-8")).hexdigest())

    def resolve_relation(self, name: str) -> str | None:
        """`database.table` for a table name as a query writes it (`orders`,
        `shop.orders`, `` `Orders` ``): a bare name in the connection's
        database, as MySQL resolves it. None when the user sees no such
        table. Catalog only."""
        from sqlglot import exp
        try:
            table = exp.to_table(name, dialect="mysql")
        except Exception:  # noqa: BLE001
            return None
        db = table.db or None
        rows = self._catalog(
            "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = COALESCE(%s, DATABASE()) AND TABLE_NAME = %s",
            (db, table.name))
        return f"{rows[0][0]}.{rows[0][1]}" if rows else None

    def introspect_schema(self, *, schema: str | None = None,
                          tables: list[str] | None = None) -> list[TableMeta]:
        """Tables and views from `information_schema` (only those the user
        can see), with InnoDB's row estimate (`TABLE_ROWS`): never a table
        scan. A schema is a MySQL database."""
        cols = self._catalog(
            "SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME, c.COLUMN_TYPE, "
            "c.IS_NULLABLE, t.TABLE_ROWS, t.TABLE_TYPE "
            "FROM information_schema.COLUMNS c "
            "JOIN information_schema.TABLES t ON t.TABLE_SCHEMA = c.TABLE_SCHEMA "
            "AND t.TABLE_NAME = c.TABLE_NAME "
            f"WHERE c.TABLE_SCHEMA NOT IN {_SYSTEM_SQL} "
            "AND (%s IS NULL OR c.TABLE_SCHEMA = %s) "
            "ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION",
            (schema, schema))
        keys = self._catalog(
            "SELECT k.TABLE_SCHEMA, k.TABLE_NAME, k.CONSTRAINT_NAME, "
            "tc.CONSTRAINT_TYPE, k.COLUMN_NAME "
            "FROM information_schema.TABLE_CONSTRAINTS tc "
            "JOIN information_schema.KEY_COLUMN_USAGE k "
            "ON k.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA "
            "AND k.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "AND k.TABLE_SCHEMA = tc.TABLE_SCHEMA AND k.TABLE_NAME = tc.TABLE_NAME "
            "WHERE tc.CONSTRAINT_TYPE IN ('PRIMARY KEY', 'UNIQUE') "
            f"AND k.TABLE_SCHEMA NOT IN {_SYSTEM_SQL} "
            "AND (%s IS NULL OR k.TABLE_SCHEMA = %s) "
            "ORDER BY k.TABLE_SCHEMA, k.TABLE_NAME, k.CONSTRAINT_NAME, "
            "k.ORDINAL_POSITION", (schema, schema))
        wanted = None if tables is None else {str(t).lower() for t in tables}

        def keep(sch: str, tbl: str) -> bool:
            return wanted is None or tbl.lower() in wanted or \
                f"{sch}.{tbl}".lower() in wanted

        by_table: dict[tuple[str, str], list[ColumnMeta]] = {}
        approx: dict[tuple[str, str], int | None] = {}
        for sch, tbl, col, native, nullable, rows, ttype in cols:
            sch, tbl, native = str(sch), str(tbl), str(native)
            if not keep(sch, tbl):
                continue
            by_table.setdefault((sch, tbl), []).append(ColumnMeta(
                name=str(col), native_type=native,
                logical_type=logical_type(native),
                nullable=str(nullable).upper() == "YES",
                time_zone=time_zone(native)))
            # A view has no estimate.
            approx[(sch, tbl)] = (int(rows) if rows is not None
                                  and str(ttype).upper() != "VIEW" else None)
        constraints: dict[tuple[str, str], dict[tuple[str, str], list[str]]] = {}
        for sch, tbl, cname, ctype, col in keys:
            ctype = "p" if str(ctype).upper() == "PRIMARY KEY" else "u"
            constraints.setdefault((str(sch), str(tbl)), {}).setdefault(
                (ctype, str(cname)), []).append(str(col))
        out = []
        for (sch, tbl), columns in by_table.items():
            pk: tuple[str, ...] = ()
            uniques: list[tuple[str, ...]] = []
            for (ctype, _cname), kcols in sorted(constraints.get((sch, tbl), {}).items()):
                if ctype == "p":
                    pk = tuple(kcols)
                elif tuple(kcols) not in uniques:
                    uniques.append(tuple(kcols))
            out.append(TableMeta(
                relation=f"{sch}.{tbl}", columns=tuple(columns),
                primary_key=pk, unique_keys=tuple(sorted(uniques)),
                approx_rows=approx.get((sch, tbl))))
        return out

    def catalog_details(self, *, schema: str | None = None) -> CatalogDetails:
        """Views, declared foreign keys and generated columns, from
        `information_schema`."""
        views = self._catalog(
            "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_TYPE LIKE '%%VIEW' AND (%s IS NULL OR TABLE_SCHEMA = %s)",
            (schema, schema))
        generated = self._catalog(
            "SELECT TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME FROM "
            "information_schema.COLUMNS WHERE GENERATION_EXPRESSION <> '' "
            "AND (%s IS NULL OR TABLE_SCHEMA = %s)", (schema, schema))
        parts: dict[tuple, list] = {}
        for sch, tbl, name, col, to_sch, to_tbl, to_col in self._catalog(
                "SELECT TABLE_SCHEMA, TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME, "
                "REFERENCED_TABLE_SCHEMA, REFERENCED_TABLE_NAME, "
                "REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE REFERENCED_TABLE_NAME IS NOT NULL "
                "AND (%s IS NULL OR TABLE_SCHEMA = %s) "
                "ORDER BY TABLE_SCHEMA, TABLE_NAME, CONSTRAINT_NAME, "
                "ORDINAL_POSITION", (schema, schema)):
            parts.setdefault((f"{sch}.{tbl}", str(name), f"{to_sch}.{to_tbl}"),
                             []).append((str(col), str(to_col)))
        return CatalogDetails(
            views=frozenset(f"{s}.{t}" for s, t in views),
            generated=frozenset((f"{s}.{t}", str(c)) for s, t, c in generated),
            foreign_keys=tuple(
                ForeignKey(table, tuple(c for c, _ in cols), to,
                           tuple(c for _, c in cols))
                for (table, _name, to), cols in parts.items()))

    def close(self) -> None:
        if self._con is not None:
            try:
                self._rollback()
                with contextlib.suppress(Exception):
                    self._con.close()
            finally:
                self._con = None


def dsn_for(spec: dict, environ: dict | None = None) -> dict:
    """PyMySQL's keyword arguments from the connection string in the
    environment variable `dsn_env` names. Never returns or prints the value
    in an error."""
    import os
    env = os.environ if environ is None else environ
    name = spec.get("dsn_env")
    value = env.get(name) if name else None
    if not value:
        raise errors.AdapterError(
            f"the environment variable {name} isn't set (it should hold "
            "the connection string, such as "
            "mysql://truequery_ro:password@host:3306/shop)")
    return parse_dsn(value)


def refusal_text(name: str, role: RoleCheckResult, spec: dict) -> str:
    """What `truequery` prints when the user can do more than read (exit 2)."""
    lines = [f"connection {name}: the user can do more than read its data, so TrueQuery won't use it. "
             "What it can do:"]
    lines += [f"  - {p}" for p in role.problems]
    lines.append("To fix it, connect as a read-only user. As an "
                 "administrator, run:")
    lines += [f"  {s}" for s in role.fix_sql]
    lines.append("Grant that user no roles (and keep writing roles out of the "
                 "server's mandatory_roles). Then put its connection string "
                 f"in the environment variable {spec.get('dsn_env')}.")
    from truequery.adapters import write_role_fix
    lines.append(write_role_fix(name, spec, who="user"))
    return "\n".join(lines)


def open_connection(name: str, spec: dict, *,
                    timeout_ms: int = DEFAULT_TIMEOUT_MS,
                    environ: dict | None = None) -> MySQLAdapter:
    """Connect, run the user check, and refuse a user that can do more than
    read unless `spec["allow_write_role"]` is true (then
    `adapter.allow_write_role` is True and every caller must say so).
    `adapters.connect` sets it from the person's own config only
    (`adapters.write_role_spec`), never DATA.md. MariaDB is refused before the user check.
    `adapter.notices` holds the TLS warning for a remote host whose
    certificate isn't checked: every caller shows it."""
    params = dsn_for(spec, environ)
    adapter = MySQLAdapter(params, connection_name=name, timeout_ms=timeout_ms)
    warning = tls_warning(name, params, spec)
    adapter.notices = (warning,) if warning else ()
    try:
        role = adapter.check_role_readonly()
    except Exception:
        adapter.close()
        raise
    adapter.role = role
    if not role.read_only:
        if not spec.get("allow_write_role"):
            adapter.close()
            raise errors.RoleRefused(refusal_text(name, role, spec), role=role)
        adapter.allow_write_role = True
    return adapter
