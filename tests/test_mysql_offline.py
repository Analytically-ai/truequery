"""MySQL pieces that need no server: the gate's MySQL rules (each escape
refused, with its reason), the comment-free text the server gets, the
connection string, SHOW GRANTS parsing, and error scrubbing."""

from __future__ import annotations

import pytest

from truequery.adapters import errors
from truequery.adapters.sql_gate import check_readonly, mysql_text, text_to_run


@pytest.mark.parametrize("sql,words", [
    # executable comments and hints: the server runs what sqlglot skips
    ("SELECT 1 /*! INTO OUTFILE '/tmp/x' */", "executable comment"),
    ("SELECT 1 /*!50000 , SLEEP(5) */", "executable comment"),
    ("/*!SELECT*/ 1", "executable comment"),
    ("SELECT /*+ MAX_EXECUTION_TIME(100000) */ 1", "optimizer hint"),
    ("SELECT /*+ SET_VAR(max_execution_time=0) */ 1", "optimizer hint"),
    # files and variables
    ("SELECT * FROM t INTO OUTFILE '/tmp/x'", "SELECT … INTO"),
    ("SELECT * INTO OUTFILE '/tmp/x' FROM t", "SELECT … INTO"),
    ("SELECT * FROM t INTO DUMPFILE '/tmp/x'", "SELECT … INTO"),
    ("SELECT a INTO @v FROM t", "SELECT … INTO"),
    ("SELECT a FROM t INTO @v", "SELECT … INTO"),
    ("SELECT a FROM t WHERE b IN (SELECT c FROM u) INTO @v, @w", "SELECT … INTO"),
    # locking reads
    ("SELECT * FROM t FOR UPDATE", "FOR UPDATE / FOR SHARE"),
    ("SELECT * FROM t FOR SHARE", "FOR UPDATE / FOR SHARE"),
    ("SELECT * FROM t FOR UPDATE NOWAIT", "FOR UPDATE / FOR SHARE"),
    ("SELECT * FROM t LOCK IN SHARE MODE", "LOCK"),
    ("SELECT 1 FROM t WHERE a IN (SELECT b FROM u FOR UPDATE)", "FOR UPDATE"),
    # functions
    ("SELECT LOAD_FILE('/etc/passwd')", "load_file"),
    ("SELECT GET_LOCK('a', 10)", "get_lock"),
    ("SELECT RELEASE_LOCK('a')", "release_lock"),
    ("SELECT audit_api_message_emit_udf('a', 'b', 'c')", "audit_api_message_emit_udf"),
    ("SELECT set_firewall_group_mode('g', 'OFF')", "set_firewall_group_mode"),
    ("SELECT load_rewrite_rules()", "load_rewrite_rules"),
    ("SELECT RELEASE_ALL_LOCKS()", "release_all_locks"),
    ("SELECT SLEEP(5)", "sleep"),
    ("SELECT a FROM t WHERE SLEEP(1) = 0", "sleep"),
    ("SELECT BENCHMARK(100000, MD5('a'))", "benchmark"),
    ("SELECT LAST_INSERT_ID(5)", "last_insert_id"),
    ("SELECT SOURCE_POS_WAIT('log', 4)", "source_pos_wait"),
    ("SELECT WAIT_FOR_EXECUTED_GTID_SET('x', 10)", "wait_for_executed_gtid_set"),
    ("SELECT service_get_write_locks('ns', 'l', 10)", "service_get_write_locks"),
    ("SELECT version_tokens_set('a=1')", "version_tokens_set"),
    ("SELECT group_replication_set_as_primary('x')", "group_replication_"),
    ("SELECT shop.f(1)", "stored function call"),
    # variables
    ("SELECT @x := 1", "assigning a variable"),
    ("SELECT a, @n := @n + 1 FROM t", "assigning a variable"),
    ("SELECT a FROM t WHERE (@x := a) > 1", "assigning a variable"),
    # statements
    ("HANDLER t OPEN", "HANDLER"),
    ("HANDLER t READ FIRST", "HANDLER"),
    ("CALL p()", "CALL"),
    ("DO SLEEP(1)", "DO"),
    ("SET @x = 1", "SET"),
    ("SET SESSION transaction_read_only = 0", "SET"),
    ("SET ROLE ALL", "SET"),
    ("SELECT 1; SELECT 2", "2 statements"),
    ("SELECT 1; DELETE FROM t", "2 statements"),
    ("LOCK TABLES t READ", "LOCK"),
    ("UNLOCK TABLES", "UNLOCK"),
    ("LOAD DATA INFILE '/x' INTO TABLE t", "LOAD"),
    ("LOAD XML INFILE '/x' INTO TABLE t", "LOAD"),
    ("TABLE t", "TABLE"),
    ("VALUES ROW(1)", "VALUES"),
    ("EXPLAIN ANALYZE SELECT 1", "DESCRIBE"),
    ("KILL QUERY 5", "KILL"),
    ("FLUSH TABLES", "FLUSH"),
    ("RESET MASTER", "RESET"),
    ("PURGE BINARY LOGS TO 'x'", "PURGE"),
    ("BINLOG 'abc'", "BINLOG"),
    ("XA START 'x'", "XA"),
    ("PREPARE s FROM 'DELETE FROM t'", "PREPARE"),
    ("EXECUTE s", "EXECUTE"),
    ("START TRANSACTION", "START"),
    ("SAVEPOINT a", "isn't a SELECT"),
    ("INSTALL PLUGIN x SONAME 'x.so'", "INSTALL"),
    ("INSTALL COMPONENT 'file://x'", "INSTALL"),
    ("CLONE LOCAL DATA DIRECTORY = '/tmp/x'", "CLONE"),
    ("IMPORT TABLE FROM '/tmp/x.sdi'", "IMPORT"),
    ("SHUTDOWN", "SHUTDOWN"),
    ("RESTART", "RESTART"),
    ("CHANGE REPLICATION SOURCE TO SOURCE_HOST='x'", "CHANGE"),
    ("STOP REPLICA", "STOP"),
    ("ANALYZE TABLE t", "ANALYZE"),
    ("OPTIMIZE TABLE t", "OPTIMIZE"),
    ("REPAIR TABLE t", "REPAIR"),
    ("CHECKSUM TABLE t", "CHECKSUM"),
    ("CACHE INDEX t IN hot", "CACHE"),
    ("RENAME TABLE a TO b", "RENAME"),
    ("SIGNAL SQLSTATE '45000'", "SIGNAL"),
    ("GET DIAGNOSTICS @n = NUMBER", "GET"),
    ("SHOW GRANTS", "SHOW"),
    ("USE mysql", "USE"),
    ("DELETE FROM t", "DELETE"),
    ("UPDATE t SET a = 1", "UPDATE"),
    ("INSERT INTO t VALUES (1)", "INSERT"),
    ("REPLACE INTO t VALUES (1)", "REPLACE"),
    ("WITH x AS (SELECT 1) DELETE FROM t", "DELETE"),
    ("CREATE TEMPORARY TABLE x (a INT)", "CREATE"),
    ("GRANT SELECT ON *.* TO u", "GRANT"),
    ("SELECT 1 --1 INTO OUTFILE '/tmp/x'", "SELECT … INTO"),
    ("SELECT 1 /* /* */ INTO OUTFILE '/tmp/x' -- */", "SELECT … INTO"),
    # text MySQL's lexer and sqlglot could read differently
    ("SELECT 'x", "quote that isn't closed"),
    ("SELECT `x", "quote that isn't closed"),
    ("SELECT 1 /* open", "comment that isn't closed"),
    ("SELECT 1\x00", "control character"),
    ("-- only a comment", "no query"),
])
def test_mysql_escapes_are_refused(sql, words):
    res = check_readonly(sql, "mysql")
    assert not res.ok, sql
    assert words in res.reason, (sql, res.reason)


@pytest.mark.parametrize("sql", [
    "SELECT o.id, SUM(o.amount) FROM shop.orders o GROUP BY o.id",
    "SELECT `a``b` FROM `shop`.`orders`",
    "SELECT 'into', \"outfile\", `lock` FROM t",
    "SELECT * FROM t WHERE a LIKE '%--%' AND b = '#x' AND c = '/*!x*/'",
    "SELECT 'it''s', 'it\\'s', \"say \\\"hi\\\"\" FROM t",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r "
    "WHERE n < 5) SELECT * FROM r",
    "SELECT a FROM t GROUP BY a WITH ROLLUP",
    "SELECT * FROM t LIMIT 5, 10",
    "SELECT JSON_EXTRACT(j, '$.a') FROM t",
    "SELECT * FROM JSON_TABLE('[1]', '$[*]' COLUMNS (x INT PATH '$')) jt",
    "SELECT @x, @@version",
    "SELECT 1 FROM DUAL",
    "SELECT 1 # a comment\n",
    "SELECT 1 -- a comment\n;",
    "SELECT 1 /* a comment */ + 1;",
    "SELECT a FROM t1 STRAIGHT_JOIN t2 USE INDEX (i) WHERE t1.x = t2.y",
    "SELECT a FROM t WHERE b REGEXP '^x' ORDER BY a DESC",
])
def test_mysql_reads_pass(sql):
    res = check_readonly(sql, "mysql")
    assert res.ok, (sql, res.reason)


def test_text_the_server_gets():
    """Comments go, a `--` that isn't one is spaced as MySQL reads it,
    strings and quoted names keep their bytes, trailing `;` goes."""
    assert mysql_text("SELECT 1--1 # x\n -- y\n;") == ("SELECT 1- -1", "")
    assert mysql_text("SELECT a /* c */ FROM t;;") == ("SELECT a   FROM t", "")
    assert mysql_text("SELECT '-- #', `/*`") == ("SELECT '-- #', `/*`", "")
    assert mysql_text("SELECT 'a\\'b' -- x") == ("SELECT 'a\\'b'", "")
    assert mysql_text("SELECT 1 --\tx") == ("SELECT 1", "")
    assert mysql_text("SELECT 1 --") == ("SELECT 1", "")
    assert text_to_run("SELECT 1 -- x", "mysql") == "SELECT 1"
    assert text_to_run("SELECT 1 -- x", "postgres") == "SELECT 1 -- x"
    with pytest.raises(ValueError):
        text_to_run("SELECT 1 /*! x */", "mysql")


def test_string_boundaries_match_the_server():
    """A backslash escapes a quote (the session keeps backslash escapes
    on), so this whole text is one string and reads nothing else."""
    res = check_readonly("SELECT 'a\\' INTO OUTFILE ' FROM t", "mysql")
    assert res.ok
    assert mysql_text("SELECT `a\\` FROM t")[0] == "SELECT `a\\` FROM t"


def test_other_dialects_unchanged():
    assert check_readonly("SELECT SLEEP(1)", "postgres").ok
    assert check_readonly("SELECT @x := 1", "duckdb").ok is not None


# -- the connection string ---------------------------------------------------

def test_parse_dsn():
    from truequery.adapters.mysql import parse_dsn
    assert parse_dsn("mysql://ro:p%40ss@db.internal:3307/shop") == {
        "user": "ro", "password": "p@ss", "host": "db.internal",
        "port": 3307, "database": "shop"}
    assert parse_dsn("mysql+pymysql://ro@db/shop?ssl_ca=/ca.pem"
                     "&ssl_verify_identity=true") == {
        "user": "ro", "password": "", "host": "db", "port": 3306,
        "database": "shop", "ssl_ca": "/ca.pem", "ssl_verify_identity": True}
    assert parse_dsn("mysql://ro@/shop?unix_socket=/tmp/mysql.sock")[
        "unix_socket"] == "/tmp/mysql.sock"


@pytest.mark.parametrize("dsn,words", [
    ("postgresql://ro:hunter2@db/shop", "must start with mysql://"),
    ("mysql://ro:hunter2@db:notaport/shop", "isn't a URL"),
    ("mysql://ro:hunter2@db/shop?local_infile=1", "doesn't take: local_infile"),
    ("mysql://ro:hunter2@db/shop?read_default_file=/x", "doesn't take"),
    ("mysql://ro:hunter2@db/shop?ssl_disabled=maybe", "true or false"),
    ("mysql://:hunter2@db/shop", "names no user"),
    ("mysql://ro:hunter2@/shop", "names no host"),
    ("mysql://ro:hunter2@db/a/b", "one database name"),
])
def test_bad_dsn_never_echoes_it(dsn, words):
    from truequery.adapters.mysql import parse_dsn
    with pytest.raises(errors.AdapterError) as info:
        parse_dsn(dsn)
    assert words in str(info.value)
    assert "hunter2" not in str(info.value)


def test_driver_missing_is_one_install_line(monkeypatch):
    import builtins
    from truequery.adapters import mysql as MY
    real = builtins.__import__

    def fake(name, *a, **k):
        if name == "pymysql":
            raise ImportError("no")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", fake)
    with pytest.raises(errors.DriverMissing) as info:
        MY.MySQLAdapter({"user": "x"}, connection_name="x")
    assert str(info.value) == ('MySQL needs the driver. Run: pip install '
                               '"truequery[mysql]"')


# -- SHOW GRANTS -----------------------------------------------------------

def _problems(lines):
    from truequery.adapters.mysql import describe_grants, write_problems
    return write_problems(describe_grants(lines))


def test_read_only_grants_have_no_problems():
    assert _problems([
        "GRANT USAGE ON *.* TO `ro`@`%`",
        "GRANT SELECT, SHOW VIEW ON `shop`.* TO `ro`@`%`",
        "GRANT SELECT (`a`, `b`) ON `shop`.`t` TO `ro`@`%`",
        "GRANT SHOW DATABASES ON *.* TO `ro`@`%`",
        "GRANT SHOW_ROUTINE ON *.* TO `ro`@`%`",
        "GRANT REFERENCES ON `shop`.* TO `ro`@`%`",
        "GRANT `reader`@`%` TO `ro`@`%`",
        "REVOKE INSERT ON `mysql`.* FROM `ro`@`%`",
        # `\_` is a literal underscore: this can't be `mysql`.
        "GRANT SELECT ON `my\\_ql`.* TO `ro`@`%`",
        "GRANT SELECT ON `mysql_shop`.`t` TO `ro`@`%`",
    ]) == []


@pytest.mark.parametrize("line,words", [
    ("GRANT ALL PRIVILEGES ON `shop`.* TO `u`@`%`", "ALL PRIVILEGES in 1 database"),
    ("GRANT INSERT ON `shop`.`t` TO `u`@`%`", "change data (INSERT) on 1 table"),
    ("GRANT UPDATE (`status`) ON `shop`.`t` TO `u`@`%`", "(UPDATE) on 1 table"),
    ("GRANT DELETE ON *.* TO `u`@`%`", "(DELETE) in every database"),
    ("GRANT CREATE, DROP ON `a`.* TO `u`@`%`", "(CREATE, DROP) in 1 database"),
    ("GRANT ALTER ROUTINE ON PROCEDURE `shop`.`p` TO `u`@`%`", "on 1 routine"),
    ("GRANT EXECUTE ON FUNCTION `shop`.`f` TO `u`@`%`", "(EXECUTE)"),
    ("GRANT FILE ON *.* TO `u`@`%`", "(FILE)"),
    ("GRANT CREATE TEMPORARY TABLES ON `shop`.* TO `u`@`%`", "TEMPORARY"),
    ("GRANT LOCK TABLES ON `shop`.* TO `u`@`%`", "(LOCK TABLES)"),
    ("GRANT PROCESS ON *.* TO `u`@`%`", "(PROCESS)"),
    ("GRANT EVENT ON `shop`.* TO `u`@`%`", "(TRIGGER, EVENT)"),
    ("GRANT TRIGGER ON `shop`.`t` TO `u`@`%`", "(TRIGGER, EVENT)"),
    ("GRANT SUPER ON *.* TO `u`@`%`", "SUPER"),
    ("GRANT RELOAD, SHUTDOWN ON *.* TO `u`@`%`", "administrative privileges (RELOAD, SHUTDOWN)"),
    ("GRANT REPLICATION SLAVE ON *.* TO `u`@`%`", "REPLICATION SLAVE"),
    ("GRANT BACKUP_ADMIN,CONNECTION_ADMIN ON *.* TO `u`@`%`", "BACKUP_ADMIN, CONNECTION_ADMIN"),
    ("GRANT SELECT ON `shop`.* TO `u`@`%` WITH GRANT OPTION", "WITH GRANT OPTION"),
    ("GRANT `r`@`%` TO `u`@`%` WITH ADMIN OPTION", "WITH ADMIN OPTION"),
    ("GRANT PROXY ON ``@`` TO `u`@`%`", "(PROXY)"),
    ("GRANT PROXY ON 'a'@'%' TO 'u'@'%' WITH GRANT OPTION", "(PROXY)"),
    ("GRANT INSERT ON `we``ird db`.`t, ON x` TO `u`@`%`", "(INSERT) on 1 table"),
    ("GRANT SOMETHING_NEW ON *.* TO `u`@`%`", "SOMETHING_NEW"),
    # Reading the server's own databases: hashes, others' statements.
    ("GRANT SELECT ON *.* TO `u`@`%`", "read the server's own databases"),
    ("GRANT SELECT ON `mysql`.* TO `u`@`%`", "read the server's own databases"),
    ("GRANT SELECT ON `mysql`.`user` TO `u`@`%`", "read the server's own databases"),
    ("GRANT SELECT (`a`) ON `performance_schema`.`t` TO `u`@`%`",
     "read the server's own databases"),
    ("GRANT SELECT ON `SYS`.* TO `u`@`%`", "read the server's own databases"),
    ("GRANT SELECT ON `m%`.* TO `u`@`%`", "read the server's own databases"),
    ("GRANT SELECT ON `my_ql`.* TO `u`@`%`", "read the server's own databases"),
    # A line TrueQuery can't read is refused, never skipped.
    ("GRANT INSERT ON shop.t TO", "couldn't read"),
    ("WHATEVER", "couldn't read"),
    ("GRANT SELECT ON `shop`.* TO `u`@`%` ; DROP", "couldn't read"),
])
def test_each_write_grant_is_named(line, words):
    problems = _problems([line])
    assert problems, line
    assert any(words in p for p in problems), (line, problems)
    assert all("shop" not in p and "`" not in p for p in problems)


# -- scrubbing --------------------------------------------------------------

class _FakeMySQLError(Exception):
    pass


_FakeMySQLError.__module__ = "pymysql.err"


@pytest.mark.parametrize("code,message", [
    (1062, "Duplicate entry 'O'Brien@example.com' for key 'customers.email'"),
    (1366, "Incorrect integer value: 'O'Brien@example.com' for column 'id' at row 1"),
    (1064, "You have an error in your SQL syntax; check the manual that "
           "corresponds to your MySQL server version for the right syntax to "
           "use near ''O'Brien@example.com' ORDER BY' at line 1"),
    (1292, "Truncated incorrect DOUBLE value: 'O\"Brien@example.com'"),
    (3141, "Invalid JSON text in argument 1 to function json_extract: "
           "\"Invalid value.\" at position 0 of 'O'Brien@example.com'"),
    (1690, "BIGINT value is out of range in '(`shop`.`t`.`a` - 'O'Brien@example.com')'"),
    (1045, "Access denied for user 'O'Brien@example.com'@'10.0.0.1' (using password: YES)"),
    (1062, "Duplicate entry 'don't O'Brien@example.com' for key 'k'"),
    (1146, "Table 'shop.O'Brien@example.com' doesn't exist"),
])
def test_mysql_messages_lose_values_even_with_quotes_inside(code, message):
    text = errors.scrub(_FakeMySQLError(code, message))
    assert text.startswith(f"_FakeMySQLError [{code}]")
    assert "Brien" not in text and "example.com" not in text, text


def test_mysql_scrub_keeps_what_helps():
    assert errors.scrub(_FakeMySQLError(1146, "Table 'shop.nope' doesn't exist")) \
        == "_FakeMySQLError [1146]: Table (…) doesn't exist"
    assert errors.scrub(_FakeMySQLError(
        1792, "Cannot execute statement in a READ ONLY transaction.")) == \
        "_FakeMySQLError [1792]: Cannot execute statement in a READ ONLY transaction"
    assert errors.scrub(_FakeMySQLError(2003, "Can't connect to MySQL server on "
                                        "'db.internal' ([Errno 61] refused)")) \
        == ("_FakeMySQLError [2003]: Can't connect to MySQL server on (…) "
            "([Errno …] refused)")
    # A value MySQL prints as a bare number goes too; contractions stay.
    assert errors.scrub(_FakeMySQLError(
        3616, "Longitude 1634627136.000000 is out of range in function "
              "st_geomfromtext. It must be within (-180.000000, 180.000000]."),
        sql="SELECT ST_GeomFromText(wkt, 4326) FROM places") \
        == ("_FakeMySQLError [3616]: Longitude … is out of range in function "
            "st_geomfromtext. It must be within (…, …]")
    assert errors.scrub(_FakeMySQLError(
        3548, "There's no spatial reference system with SRID 4326.")) == \
        "_FakeMySQLError [3548]: There's no spatial reference system with SRID …"
    # A SIGNAL's message is text someone wrote: never shown.
    assert errors.scrub(_FakeMySQLError(1644, "secret: alice@example.com")) == \
        "_FakeMySQLError [1644]: a routine or trigger raised an error (SIGNAL)"


def test_the_timeout_is_capped():
    """DATA.md is committed: no cloned repo holds a query open for hours."""
    from truequery import resultcheck as RC
    from truequery.adapters.sqlite import check_limits
    assert RC.caps_from_config({"verify_query": {"timeout_ms": 300_000}}) == \
        (RC.DEFAULT_MAX_ROWS, 300_000)
    with pytest.raises(ValueError, match="at most 300000"):
        RC.caps_from_config({"verify_query": {"timeout_ms": 300_001}})
    with pytest.raises(ValueError, match="at most 300000"):
        check_limits(1, 86_400_000)
