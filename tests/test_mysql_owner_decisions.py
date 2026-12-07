"""MySQL decisions that need no server: only MySQL's built-in functions
pass the gate (plus the owner's own `mysql_functions`, never DATA.md's),
the TLS warning for a remote host whose certificate isn't checked, MariaDB
refused before the user check, and group keys matched the way MySQL
compares text."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from truequery import mcp_server, project as P, settings
from truequery.adapters import errors
from truequery.adapters import mysql_builtins as B
from truequery.adapters.base import QueryResult, RoleCheckResult
from truequery.adapters.sql_gate import check_readonly, mysql_builtins_for
from truequery.resultmetric import _group_maps

def config_hint() -> str:
    """The hint as the product shows it on this OS (a Windows path uses \\)."""
    return f"add it to mysql_functions in {settings.user_config_label()}"


def _user_config(home: Path, text: str) -> None:
    path = home / ".config" / "truequery" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# -- the function allowlist ----------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*), COUNT(DISTINCT customer_id), SUM(amount) FROM orders",
    "SELECT CAST(a AS DATETIME(6)), CAST(b AS DECIMAL(10,2)), CAST(c AS CHAR(10)), "
    "CAST(d AS UNSIGNED), CONVERT(e, DATETIME(6)), CONVERT(f USING utf8mb4), "
    "CONVERT(g, CHAR(5)) FROM t",
    "SELECT EXTRACT(YEAR FROM d), d + INTERVAL 1 DAY, DATE_ADD(d, INTERVAL 2 HOUR), "
    "INTERVAL(5, 1, 10) FROM t",
    "SELECT IF(a > 1, 'x', 'y'), CASE WHEN a THEN 1 ELSE 0 END, IFNULL(a, 0), "
    "COALESCE(a, b), NULLIF(a, 0) FROM t",
    "SELECT GROUP_CONCAT(DISTINCT name ORDER BY name SEPARATOR ', '), "
    "JSON_ARRAYAGG(id) FROM t GROUP BY g",
    "SELECT ROW_NUMBER() OVER (PARTITION BY a ORDER BY b), RANK() OVER w, "
    "LAG(x, 1) OVER (ORDER BY d ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) "
    "FROM t WINDOW w AS (ORDER BY d)",
    "SELECT NTH_VALUE(x, 2) OVER w, NTILE(4) OVER (), CUME_DIST() OVER "
    "(ORDER BY x) FROM t WINDOW w AS (ORDER BY d)",
    "SELECT jt.* FROM t, JSON_TABLE(t.j, '$[*]' COLUMNS (id INT PATH '$.id', "
    "name VARCHAR(40) PATH '$.name', d DATETIME(6) PATH '$.d', NESTED PATH "
    "'$.tags[*]' COLUMNS (tag VARCHAR(10) PATH '$'))) AS jt",
    "SELECT JSON_VALUE(j, '$.a' RETURNING DECIMAL(10,2)), "
    "JSON_VALUE(j, '$.d' RETURNING DATETIME(6)) FROM t",
    "WITH RECURSIVE c (n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 5), "
    "d (m) AS (SELECT 2) SELECT * FROM c, d",
    "SELECT * FROM (SELECT 1, 2) AS dt (a, b) JOIN (SELECT 3) x (c) ON TRUE",
    "SELECT * FROM t WHERE MATCH (title, body) AGAINST ('x' IN NATURAL LANGUAGE MODE)",
    "SELECT * FROM t WHERE a = ANY (SELECT a FROM u) AND b <> SOME (SELECT b "
    "FROM u) AND c > ALL (SELECT c FROM u) AND EXISTS (SELECT 1) AND d IN (1, 2) "
    "AND (e, f) = ROW(1, 2) AND 3 MEMBER OF ('[1,3]')",
    "SELECT TRIM(BOTH 'x' FROM s), POSITION('a' IN s), SUBSTRING(s FROM 2 FOR 3), "
    "CHAR(65 USING utf8mb4), WEIGHT_STRING(s AS CHAR(4)), GET_FORMAT(DATE, 'EUR'), "
    "TIMESTAMPDIFF(MONTH, a, b) FROM t",
    "SELECT * FROM t USE INDEX (idx_a) JOIN u FORCE INDEX FOR JOIN (PRIMARY) "
    "ON t.id = u.id",
    "SELECT * FROM t PARTITION (p0, p1) JOIN LATERAL (SELECT 1) AS l ON TRUE",
    "SELECT LEFT(s, 2), RIGHT(s, 2), REPLACE(s, 'a', 'b'), INSERT(s, 1, 2, 'x'), "
    "MOD(a, 3), a DIV 2, DATABASE(), USER(), CURRENT_USER(), NOW(), "
    "CURRENT_TIMESTAMP(), UTC_DATE(), LAST_DAY(d), VERSION() FROM t",
    "SELECT ST_Distance_Sphere(POINT(1, 2), POINT(3, 4)), Lower('A'), uPpEr('a')",
    "SELECT CAST(ts AT TIME ZONE '+00:00' AS DATETIME(6)) FROM t",
    "SELECT upper ('a'), concat ('a', 'b') FROM t",   # a space is fine for these
    # a name in a string, a comment or as a quoted column isn't a call
    "SELECT 'my_fn(1)' AS s, `my_fn` FROM t",
    "SELECT 1 /* my_fn(1) */ FROM t # my_fn(2)",
    "SELECT 1 FROM t -- my_fn(3)",
    "SELECT 0x41, 0b101, 1e5, 12 FROM t WHERE a IN (0x1F, 0b1)",
])
def test_builtins_and_grammar_pass(sql):
    res = check_readonly(sql, "mysql")
    assert res.ok, (sql, res.reason)


@pytest.mark.parametrize("sql,words", [
    ("SELECT my_fn(1) FROM t", "the query calls my_fn(), which isn't one of "
     "MySQL's built-in functions, so TrueQuery won't run it"),
    ("SELECT MY_FN(1) FROM t", "calls MY_FN()"),
    ("SELECT my_fn (1) FROM t", "calls my_fn()"),
    ("SELECT `my_fn`(1) FROM t", "in backticks"),
    # backticks or a space make MySQL look up a stored function, even for
    # a built-in's name (checked on MySQL 8.4)
    ("SELECT `avg`(x) FROM t", "in backticks"),
    ("SELECT `upper`('a') FROM t", "in backticks"),
    ("SELECT sum (amount) FROM orders", "a space between sum and its parenthesis"),
    ("SELECT count (*) FROM t", "a space between count"),
    ("SELECT sum/**/(amount) FROM orders", "a space between sum"),
    ("SELECT shop.my_fn(1) FROM t", "stored function call"),
    ("SELECT `shop`.`upper`('a') FROM t", "stored function call"),
    ("SELECT shop . my_fn (1)", "stored function call"),
    ("SELECT shop.in(1)", "stored function call"),   # any word after a dot
    # MySQL's identifiers take every character from U+0080 up, a no-break
    # space included: the name is the whole run, not its ASCII tail
    ("SELECT my\u20acupper(1)", "calls my\u20acupper()"),
    ("SELECT upper\u00a0(1)", "isn't one of MySQL's built-in functions"),
    ("SELECT x = any(1) FROM t", "any()"),           # ANY ( needs a subquery
    ("SELECT UPPER(CONCAT(LOWER(a), my_fn(b))) FROM t", "my_fn()"),
    ("WITH c AS (SELECT my_fn(a) AS x FROM t) SELECT x FROM c", "my_fn()"),
    ("SELECT a FROM (SELECT my_fn(a) AS a FROM t) s", "my_fn()"),
    ("SELECT a FROM t ORDER BY my_fn(a)", "my_fn()"),
    ("SELECT a, COUNT(*) FROM t GROUP BY a HAVING my_fn(COUNT(*)) > 1", "my_fn()"),
    ("SELECT a FROM t WHERE a IN (SELECT my_fn(b) FROM u)", "my_fn()"),
    # other dialects' functions: a loadable function could have the name
    ("SELECT array_agg(a) FROM t", "array_agg()"),
    ("SELECT nvl(a, 0) FROM t", "nvl()"),
    ("SELECT 1upper(2) FROM t", "1upper()"),
    ("SELECT up$per(1) FROM t", "up$per()"),
    ("SELECT columns(1) FROM t", "columns()"),
    ("SELECT any(1) FROM t", "any()"),
    # the side-effect list still names the function
    ("SELECT `sleep`(1)", "the function sleep isn't allowed"),
    ("SELECT sys_exec('id')", "the function sys_exec isn't allowed"),
    # names MySQL reads as identifiers, though they start like a number
    ("SELECT 0xevil(1)", "calls 0xevil()"),
    ("SELECT 0x(1)", "calls 0x()"),
    ("SELECT 0b1evil(1)", "calls 0b1evil()"),
    ("SELECT 12abc(1)", "calls 12abc()"),
    # digits outside ASCII are name characters to MySQL, not a number
    ("SELECT \u0661\u0662(1)", "calls \u0661\u0662()"),
    ("SELECT \uff11\uff12(1)", "isn't plain ASCII"),
    # Python's Unicode case rules aren't MySQL's: these aren't SUM, IFNULL,
    # FIELD or IF
    ("SELECT \u017fum(1)", "calls \u017fum()"),
    ("SELECT \u0131fnull(1, 2)", "calls \u0131fnull()"),
    ("SELECT \ufb01eld(1, 2)", "calls \ufb01eld()"),
    ("SELECT \u0131f(1, 2, 3)", "calls \u0131f()"),
    # a backtick inside a quoted name is shown quoted again, as written
    ("SELECT ```evil`(1)", "calls ```evil`() with its name in backticks"),
])
def test_other_functions_refused(sql, words):
    res = check_readonly(sql, "mysql")
    assert not res.ok, sql
    assert words in res.reason, (sql, res.reason)


def test_any_table_is_a_subquery():
    """`1 = ANY (TABLE u)` is a subquery to the allowlist (sqlglot can't
    parse it yet, so the gate refuses it as unparseable, as before)."""
    from truequery.adapters.sql_gate import _mysql_call_refusal
    assert _mysql_call_refusal("SELECT * FROM t WHERE 1 = ANY (TABLE u) "
                               "AND 2 = SOME (TABLE u)") is None


def test_refusal_says_how_to_allow_it():
    reason = check_readonly("SELECT my_fn(1)", "mysql").reason
    assert config_hint() in reason and "your own config, not the project's" in reason
    assert "tq " not in reason
    spaced = check_readonly("SELECT sum (1)", "mysql").reason
    assert "Write sum( with no space" in spaced


def test_owner_config_allows_named_functions(isolated_home):
    _user_config(isolated_home, "mysql_functions: [my_fn, Other_Fn]\n")
    for sql in ("SELECT my_fn(1)", "SELECT MY_FN (1)", "SELECT `my_fn`(1)",
                "SELECT other_fn(1)"):
        assert check_readonly(sql, "mysql").ok, sql
    assert not check_readonly("SELECT third_fn(1)", "mysql").ok
    assert not check_readonly("SELECT shop.my_fn(1)", "mysql").ok
    # the side-effect list wins over the config
    _user_config(isolated_home, "mysql_functions: [sleep, sys_exec]\n")
    assert "isn't allowed" in check_readonly("SELECT SLEEP(1)", "mysql").reason
    assert "isn't allowed" in check_readonly("SELECT sys_exec('x')", "mysql").reason


@pytest.mark.parametrize("text", [
    "mysql_functions: my_fn\n",
    "mysql_functions: [shop.my_fn]\n",
    "mysql_functions: [1]\n",
    "mysql_functions: ['my fn']\n",
])
def test_owner_config_must_be_names(isolated_home, text):
    _user_config(isolated_home, text)
    reason = check_readonly("SELECT my_fn(1)", "mysql").reason
    assert "mysql_functions must be a list of function names" in reason
    assert check_readonly("SELECT UPPER('a')", "mysql").ok   # not read


def test_data_md_cant_allow_functions(tmp_path):
    (tmp_path / "DATA.md").write_text(
        "```tq-config\nversion: 1\nmysql_functions: [my_fn]\n```\n", encoding="utf-8")
    with pytest.raises(P.ConfigError) as exc:
        P.load_config(str(tmp_path))
    assert "mysql_functions can't be set in DATA.md" in str(exc.value)
    assert settings.user_config_label() in str(exc.value)
    (tmp_path / "DATA.md").write_text(
        "```tq-config\nversion: 1\nconnections:\n  shop_my: {kind: mysql, "
        "dsn_env: X, mysql_functions: [my_fn]}\n```\n", encoding="utf-8")
    with pytest.raises(P.ConfigError) as exc:
        P.load_config(str(tmp_path))
    assert "connections.shop_my.mysql_functions can't be set in DATA.md" in str(exc.value)


@pytest.mark.parametrize("version,ok,refused", [
    # 9.x's vector and duality functions aren't built-ins on 8.x, so a
    # loadable function there could have the name
    ("8.0.40", ["MD5('a')", "INET6_ATON('::1')", "SHA1('a')"],
     ["VECTOR_DIM(a)", "ETAG(a)", "VERSION_WITH_UPDATE()"]),
    # VERSION_WITH_UPDATE: introduced in 9.7.4 (the 9.7 manual)
    ("8.4.13", ["MD5('a')", "INET6_ATON('::1')", "IS_IPV4('1.2.3.4')"],
     ["STRING_TO_VECTOR('[1]')", "VERSION_WITH_UPDATE()"]),
    # 9.1: from the 9.1.0 server (no 9.1 manual: it redirects to 9.7's)
    ("9.1.0", ["UPPER('a')", "MD5('a')", "SHA1('a')", "INET6_ATON('::1')",
               "VECTOR_DIM(a)", "STRING_TO_VECTOR('[1]')", "GTID_SUBSET('a', 'b')"],
     ["ETAG(a)", "JSON_DUALITY_OBJECT(a)", "VERSION_WITH_UPDATE()"]),
    # between 8.4 and 9.1: only what both have
    ("9.0.1", ["MD5('a')", "INET6_ATON('::1')"], ["VECTOR_DIM(a)", "ETAG(a)"]),
    # between 9.1 and 9.7: only what both have. MD5, SHA and SHA1 pass on
    # every version: MySQL 9.6 moved them into its classic_hashing
    # component, allowed as such (COMPONENT_FUNCTIONS)
    ("9.4.0", ["VECTOR_DIM(a)", "INET6_ATON('::1')", "SHA2('a', 256)",
               "MD5('a')", "SHA1('a')", "SHA('a')"],
     ["ETAG(a)", "VERSION_WITH_UPDATE()"]),
    ("9.6.0", ["MD5('a')", "SHA1('a')", "SHA('a')", "VECTOR_DIM(a)"],
     ["ETAG(a)", "VERSION_WITH_UPDATE()"]),
    ("9.7.0", ["VECTOR_DIM(a)", "ETAG(a)", "INET6_ATON('::1')",
               "GTID_SUBSET('a', 'b')", "SHA2('a', 256)", "MD5('a')",
               "SHA1('a')", "SHA('a')"],
     ["VERSION_WITH_UPDATE()"]),
    ("9.7.4", ["VERSION_WITH_UPDATE()", "VECTOR_DIM(a)", "MD5('a')"], []),
    ("8.0.44-0ubuntu0.24.04.1", ["MD5('a')"], ["VECTOR_DIM(a)"]),
    ("9.7.1-commercial", ["VECTOR_DIM(a)", "MD5('a')"], ["VERSION_WITH_UPDATE()"]),
    ("10.0.0", ["VECTOR_DIM(a)", "MD5('a')", "VERSION_WITH_UPDATE()"],
     []),                                              # newest series' list
    ("garbled", ["UPPER('a')", "MD5('a')"], ["VECTOR_DIM(a)"]),  # every version's
    ("", ["UPPER('a')", "MD5('a')"], ["VECTOR_DIM(a)", "VERSION_WITH_UPDATE()"]),
])
def test_builtins_follow_the_server_version(version, ok, refused):
    for call in ok:
        res = check_readonly(f"SELECT {call} FROM t", "mysql", server_version=version)
        assert res.ok, (version, call, res.reason)
    for call in refused:
        res = check_readonly(f"SELECT {call} FROM t", "mysql", server_version=version)
        assert not res.ok, (version, call)
        shown = f"MySQL {version}" if version else "its version couldn't be read"
        assert f"can't confirm is a built-in function on this server ({shown})" \
            in res.reason or "isn't one of MySQL's built-in" in res.reason
        assert config_hint() in res.reason
    # before connecting, the gate doesn't know the version: any version's
    # built-in passes, and the adapter checks again with the version
    for call in ok + refused:
        assert check_readonly(f"SELECT {call} FROM t", "mysql").ok, call


def test_owner_config_allows_a_version_gap(isolated_home):
    assert not check_readonly("SELECT ETAG(a) FROM t", "mysql",
                              server_version="9.4.0").ok
    _user_config(isolated_home, "mysql_functions: [etag]\n")
    assert check_readonly("SELECT ETAG(a) FROM t", "mysql",
                          server_version="9.4.0").ok


def test_unreadable_config_keeps_the_reason(isolated_home):
    _user_config(isolated_home, "mysql_functions: my_fn\n")
    spaced = check_readonly("SELECT sum (1)", "mysql").reason
    assert "a space between sum and its parenthesis" in spaced
    assert "mysql_functions must be a list" in spaced
    quoted = check_readonly("SELECT `avg`(1)", "mysql").reason
    assert "in backticks" in quoted and "mysql_functions must be a list" in quoted


def test_other_dialects_keep_their_gate():
    for d in ("postgres", "sqlite", "duckdb"):
        assert check_readonly("SELECT my_fn(1)", d).ok, d


def test_functions_the_checks_use_are_builtins():
    """Every function the result checks' own queries call on MySQL, on
    every version."""
    used = {"COUNT", "SUM", "MIN", "MAX", "AVG", "LOWER", "COALESCE", "ROUND",
            "CAST", "ABS", "IF", "IFNULL", "LENGTH", "CHAR_LENGTH", "CONCAT"}
    assert used <= mysql_builtins_for("5.7.0")   # the names every version has
    assert used <= B.BUILTIN_FUNCTIONS
    assert B.SPACE_SENSITIVE <= B.BUILTIN_FUNCTIONS
    assert {"IN", "EXISTS", "OVER", "AS", "SELECT", "INTERVAL"} <= B.RESERVED_WORDS


# -- TLS -----------------------------------------------------------------------

def test_tls_warning_cases():
    from truequery.adapters.mysql import parse_dsn, tls_params, tls_warning
    spec = {"kind": "mysql", "dsn_env": "TQ_DSN"}

    def warn(dsn):
        return tls_warning("shop_my", parse_dsn(dsn), spec)
    line = warn("mysql://ro:s3cretpw@db.example.com:3306/shop")
    assert line.startswith("connection shop_my: the server's certificate isn't "
                           "checked (no ssl_ca in the connection string)")
    assert "ssl_ca" in line and "TQ_DSN" in line and "\n" not in line
    assert "s3cretpw" not in line and "db.example.com" not in line
    assert "TLS is off" in warn("mysql://ro:pw@db.example.com/shop?ssl_disabled=true")
    assert "ssl_verify_cert=false" in warn(
        "mysql://ro:pw@db.example.com/shop?ssl_ca=/ca.pem&ssl_verify_cert=false")
    for dsn in ("mysql://ro:pw@localhost/shop", "mysql://ro:pw@127.0.0.1:3307/shop",
                "mysql://ro:pw@[::1]:3306/shop", "mysql://ro:pw@LOCALHOST/shop",
                "mysql://ro:pw@/shop?unix_socket=/tmp/mysql.sock",
                "mysql://ro:pw@db.example.com/shop?ssl_ca=/ca.pem"):
        assert warn(dsn) is None, dsn
    # PyMySQL checks the certificate only when asked: ssl_ca asks for it.
    assert tls_params({"ssl_ca": "/ca.pem"})["ssl_verify_cert"] is True
    assert tls_params({"ssl_ca": "/ca.pem", "ssl_verify_cert": False})[
        "ssl_verify_cert"] is False
    assert "ssl_verify_cert" not in tls_params({"host": "h"})
    # ... and for the host name it was issued for, unless told otherwise
    assert tls_params({"ssl_ca": "/ca.pem"})["ssl_verify_identity"] is True
    assert tls_params({"ssl_ca": "/ca.pem", "ssl_verify_identity": False})[
        "ssl_verify_identity"] is False
    assert "ssl_verify_identity" not in tls_params(
        {"ssl_ca": "/ca.pem", "ssl_verify_cert": False})
    assert "ssl_verify_identity" not in tls_params({"host": "h"})
    # a local host or socket: the certificate, not the host name (MySQL's
    # auto-generated certificates name no host)
    for local in ({"host": "127.0.0.1"}, {"host": "localhost"},
                  {"unix_socket": "/tmp/mysql.sock"}):
        out = tls_params({"ssl_ca": "/ca.pem", **local})
        assert out["ssl_verify_cert"] is True and "ssl_verify_identity" not in out
    # checking the host name makes PyMySQL check the certificate: no warning
    assert warn("mysql://ro:pw@db.example.com/shop?ssl_ca=/ca.pem"
                "&ssl_verify_cert=false&ssl_verify_identity=true") is None
    assert "ssl_verify_cert" not in tls_params({"ssl_ca": "/c", "ssl_disabled": True})
    line = warn("mysql://ro:pw@db.example.com/shop?ssl_ca=/ca.pem"
                "&ssl_verify_identity=false")
    assert "not the host name" in line and "ssl_verify_identity=false" in line
    # TLS off with a CA named: the fix is to turn TLS on, not to add a CA
    line = warn("mysql://ro:pw@db.example.com/shop?ssl_ca=/ca.pem&ssl_disabled=true")
    assert line.endswith("To check it, remove ssl_disabled")
    assert "?ssl_ca" not in warn("mysql://ro:pw@db.example.com/shop?charset=utf8mb4")


class _FakeMySQL:
    """Stands in for MySQLAdapter: read-only user, one-row answers."""
    dialect = "mysql"

    def __init__(self, params, *, connection_name, timeout_ms=15_000):
        self.connection_name = connection_name
        self.allow_write_role = False
        self.notices = ()
        self.role = None

    def check_role_readonly(self):
        return RoleCheckResult(read_only=True, how="read only (fake)")

    @contextlib.contextmanager
    def transaction(self):
        yield self

    def execute_readonly(self, sql, *, max_rows=10_000, timeout_ms=15_000,
                         max_bytes=None):
        assert check_readonly(sql, "mysql").ok, sql
        return QueryResult(columns=("x",), rows=((1,),), row_count=1,
                           truncated=False, bytes_scanned=None, duration_ms=1,
                           query_sha256="0" * 64)

    def resolve_relation(self, name):
        return None

    def introspect_schema(self, **_):
        return []

    def close(self):
        pass


def _mysql_project(tmp_path, monkeypatch, dsn):
    from truequery.adapters import mysql
    monkeypatch.setattr(mysql, "MySQLAdapter", _FakeMySQL)
    monkeypatch.setenv("TQ_DSN", dsn)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        "  shop_my: {kind: mysql, dsn_env: TQ_DSN}\ndefault_connection: shop_my\n"
        "```\n", encoding="utf-8")
    return root


def _run(root, monkeypatch, argv):
    from resultcheck_shop import run_cli
    return run_cli(argv, monkeypatch, root)


def test_tls_warning_on_the_cli_in_evidence_and_over_mcp(tmp_path, monkeypatch):
    root = _mysql_project(tmp_path, monkeypatch,
                          "mysql://ro:s3cretpw@db.example.com:3306/shop")
    code, out, err = _run(root, monkeypatch, ["verify", "--sql", "SELECT 1 AS x"])
    assert code in (0, 1), err
    line = ("truequery: connection shop_my: the server's certificate isn't "
            "checked (no ssl_ca in the connection string)")
    assert line in err
    record = json.loads((root / ".truequery" / "evidence.jsonl")
                        .read_text(encoding="utf-8").splitlines()[-1])
    assert any("certificate isn't checked" in w for w in record["warnings"])
    _, out, _ = _run(root, monkeypatch, ["verify", "--sql", "SELECT 1 AS x", "--json"])
    assert any("certificate isn't checked" in w for w in json.loads(out)["warnings"])
    srv = mcp_server.MCPServer(root=str(root))
    srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}}})
    resp = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": "truequery_verify_query",
                                          "arguments": {"sql": "SELECT 1 AS x"}}})
    text = resp["result"]["content"][0]["text"]
    assert "certificate isn't checked" in text
    blob = err + out + text + (root / ".truequery" / "evidence.jsonl").read_text()
    assert "s3cretpw" not in blob and "db.example.com" not in blob


def test_no_tls_warning_for_a_local_server(tmp_path, monkeypatch):
    root = _mysql_project(tmp_path, monkeypatch, "mysql://ro:pw@127.0.0.1:3306/shop")
    code, out, err = _run(root, monkeypatch, ["verify", "--sql", "SELECT 1 AS x"])
    assert code in (0, 1), err
    assert "certificate" not in err


# -- MariaDB -------------------------------------------------------------------

@pytest.mark.parametrize("version,shown", [
    ("5.5.5-10.11.6-MariaDB-1:10.11.6+maria~ubu2204", "10.11.6"),
    ("11.4.2-MariaDB-ubu2404", "11.4.2"),
])
def test_mariadb_refused_before_the_user_check(tmp_path, monkeypatch, version, shown):
    pymysql = pytest.importorskip("pymysql")
    from truequery.adapters import mysql
    connects = []

    class Con:
        client_flag = 0

        def get_server_info(self):
            return version

        def close(self):
            pass

    def connect(**kw):
        connects.append(kw)
        return Con()
    monkeypatch.setattr(pymysql, "connect", connect)
    with pytest.raises(errors.ServerUnsupported) as exc:
        mysql.MySQLAdapter({"host": "db", "user": "ro"}, connection_name="shop_my")
    assert str(exc.value) == (
        f"connection shop_my: the server is MariaDB {shown}, which TrueQuery "
        "doesn't support yet. Supported: MySQL 8.0 and later.")
    assert len(connects) == 1   # no role-check connection, no session set-up
    root = tmp_path / "p"
    root.mkdir()
    (root / "DATA.md").write_text(
        "```tq-config\nversion: 1\nconnections:\n  shop_my: {kind: mysql, "
        "dsn_env: TQ_DSN}\ndefault_connection: shop_my\n```\n", encoding="utf-8")
    monkeypatch.setenv("TQ_DSN", "mysql://ro:pw@127.0.0.1/shop")
    for argv in (["verify", "--sql", "SELECT 1 AS x"], ["verify", "--schema"],
                 ["init", "--from-db", "shop_my"]):
        code, out, err = _run(root, monkeypatch, argv)
        if argv[1] == "--schema":
            continue   # no contract on the connection: nothing opened
        assert code == 2, (argv, err)
        assert (f"truequery: connection shop_my: the server is MariaDB {shown}, "
                "which TrueQuery doesn't support yet") in err


def test_adapter_checks_with_the_server_version():
    """The adapter gives the gate the version from the handshake, so a
    name that is a built-in only in another version never reaches it."""
    pytest.importorskip("pymysql")
    from truequery.adapters import mysql
    adapter = object.__new__(mysql.MySQLAdapter)
    adapter.server_version = "8.0.40"
    with pytest.raises(errors.QueryRefused) as exc:
        adapter.execute_readonly("SELECT VECTOR_DIM(a) FROM t")
    assert "can't confirm is a built-in function on this server (MySQL 8.0.40)" in str(exc.value)


def test_host_name_mismatch_says_how_to_connect(monkeypatch):
    pymysql = pytest.importorskip("pymysql")
    import ssl
    from truequery.adapters import mysql
    cause = ssl.SSLCertVerificationError(1, "certificate verify failed: "
                                         "Hostname mismatch")
    cause.verify_code = 62

    def connect(**kw):
        assert kw["ssl_verify_identity"] is True
        exc = pymysql.err.OperationalError(
            2003, f"Can't connect to MySQL server on 'db.example.com' ({cause})")
        exc.original_exception = cause
        raise exc
    monkeypatch.setattr(pymysql, "connect", connect)
    with pytest.raises(errors.AdapterError) as exc:
        mysql.MySQLAdapter({"host": "db.example.com", "user": "ro",
                            "ssl_ca": "/ca.pem"}, connection_name="shop_my")
    text = str(exc.value)
    assert text.startswith("can't connect: ")
    assert "isn't issued for the host name" in text
    assert "ssl_verify_identity=false" in text and "db.example.com" not in text


def test_mysql_is_not_mariadb():
    from truequery.adapters.mysql import mariadb_version
    assert mariadb_version("8.4.13") is None
    assert mariadb_version("8.0.44-0ubuntu0.24.04.1") is None
    assert mariadb_version("") is None


# -- MySQL's comparison for group keys ------------------------------------------

def test_metric_groups_match_as_mysql_compares():
    mine = [(["Paid"], 10), (["refunded"], 2)]
    theirs = [(["paid"], 10), (["Refunded"], 2)]
    a, b = _group_maps(mine, theirs, "mysql")
    assert set(a) == set(b)
    # a case-sensitive column keeps 'Paid' and 'paid' apart on the server:
    # then the keys stay exact
    a, b = _group_maps([(["Paid"], 1), (["paid"], 2)], [(["paid"], 2)], "mysql")
    assert set(a) == {("Paid",), ("paid",)} and set(b) == {("paid",)}
    # other databases compare text exactly
    a, b = _group_maps(mine, theirs, "duckdb")
    assert set(a) != set(b)
