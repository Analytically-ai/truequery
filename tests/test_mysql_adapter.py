"""The MySQL adapter against a real MySQL 8 (TRUEQUERY_TEST_MYSQL_DSN): the
user check on every connect (privileges at every level and through every
kind of role), the read-only session, the gate, timeouts that leave
nothing running, and scrubbed errors. Each layer is proven on its own:
with the gate off, the server still refuses the write."""

from __future__ import annotations

import os
import time

import pytest

import mysql_shop
from truequery.adapters import errors, mysql_builtins, sql_gate

REFUSED = {
    "super": ("it can change data (INSERT, UPDATE, DELETE) in every database",
              "(FILE)", "WITH GRANT OPTION"),
    "dbwrite": ("it can change data (INSERT, UPDATE, DELETE) in 1 database",),
    "tblwrite": ("it can change data (INSERT) on 1 table",),
    "colwrite": ("it can change data (UPDATE) on 1 table",),
    "global": ("it can change data (DELETE) in every database",),
    "defrole": ("it can change data (INSERT, UPDATE) on 1 table, through "
                "its roles",),
    "nested": ("it can change data (INSERT, UPDATE) on 1 table, through "
               "its roles",),
    "inactive": ("it can change data (INSERT, UPDATE) on 1 table, through "
                 "its roles",),
    "file": ("it can read and write files on the database server (FILE)",),
    "temp": ("(CREATE TEMPORARY TABLES), which a read-only transaction "
             "still allows",),
    "exec": ("it can run stored procedures and functions (EXECUTE)",),
    "lock": ("it can lock tables (LOCK TABLES)",),
    "process": ("it can see every session's running statements (PROCESS)",),
    "grantopt": ("it can give its privileges to other users (WITH GRANT "
                 "OPTION)",),
    "event": ("(TRIGGER, EVENT)",),
    "trigger": ("(TRIGGER, EVENT)",),
    "admin": ("it has administrative privileges (SYSTEM_VARIABLES_ADMIN)",),
    "allread": ("it can read the server's own databases (SELECT on *.*, or "
                "on mysql, performance_schema or sys): password hashes and "
                "other sessions' statements",),
    "sysread": ("it can read the server's own databases",),
}


@pytest.fixture(scope="module")
def shop():
    s = mysql_shop.Shop()
    yield s
    s.drop()


def _open(shop, who, allow=False, **kw):
    from truequery.adapters import mysql as MY
    return MY.open_connection(
        "shop_my", {"kind": "mysql", "dsn_env": "TQ_DSN",
                    "allow_write_role": allow},
        environ={"TQ_DSN": shop.dsn(who)}, **kw)


def _running(shop, user):
    """Statements of `user` the server is still running (not idle)."""
    rows = shop.run_admin([
        "SELECT COUNT(*) FROM information_schema.PROCESSLIST "
        f"WHERE USER = '{user}' AND COMMAND = 'Query'"])[0]
    return rows[0][0]


def test_read_only_user_is_accepted(shop):
    a = _open(shop, "ro")
    try:
        assert a.role.read_only and not a.allow_write_role
        assert "SET ROLE NONE and ALL" in a.role.how
        res = a.execute_readonly(f"SELECT COUNT(*) AS n FROM {shop.db}.orders")
        assert res.rows == ((6,),) and res.columns == ("n",)
        # A bare name reads the connection's database.
        assert a.execute_readonly("SELECT COUNT(*) FROM orders").rows == ((6,),)
    finally:
        a.close()


def test_role_check_runs_on_its_own_connection(shop, monkeypatch):
    """SET ROLE never runs on the connection used for queries. On MySQL 8.0,
    after SET ROLE NONE a user whose SELECT comes from a plain grant loses
    it for the rest of that connection (SET ROLE ALL or DEFAULT doesn't
    restore it), so the check gets a throwaway connection, closed
    afterwards, and the queries a fresh one."""
    import pymysql
    seen = []  # (connection, statement) for every statement sent
    real_connect = pymysql.connect

    class Spy:
        def __init__(self, con):
            self._con = con

        def __getattr__(self, name):
            return getattr(self._con, name)

        def cursor(self, *a, **k):
            cur = self._con.cursor(*a, **k)
            real_execute, owner = cur.execute, self

            def execute(sql, args=None):
                seen.append((owner, str(sql)))
                return real_execute(sql, args)
            cur.execute = execute
            return cur

    def connect(**kw):
        return Spy(real_connect(**kw))
    monkeypatch.setattr(pymysql, "connect", connect)
    a = _open(shop, "ro")
    try:
        role_cons = {c for c, sql in seen if sql.upper().startswith("SET ROLE")}
        assert role_cons and a._con not in role_cons
        assert all(c._con.open is False for c in role_cons)  # closed
        # Queries and the catalog work after the check, on the query
        # connection.
        assert a.execute_readonly("SELECT COUNT(*) FROM orders").rows == ((6,),)
        names = {t.relation for t in a.introspect_schema(schema=shop.db)}
        assert f"{shop.db}.orders" in names
        assert not any(sql.upper().startswith("SET ROLE")
                       for c, sql in seen if c is a._con)
    finally:
        a.close()



@pytest.mark.parametrize("who", sorted(REFUSED))
def test_write_capable_users_are_refused_with_the_fix(shop, who):
    with pytest.raises(errors.RoleRefused) as info:
        _open(shop, who)
    text = str(info.value)
    for words in REFUSED[who]:
        assert words in text, (who, text)
    assert "the user can do more than read its data, so TrueQuery won't use it" in text
    assert "CREATE USER 'truequery_ro'@'%' IDENTIFIED BY '…';" in text
    assert (f"GRANT SELECT, SHOW VIEW ON `{shop.db}`.* TO "
            "'truequery_ro'@'%';") in text
    # Opened directly (no project): the fix points at the person's own
    # config, never DATA.md.
    assert "allow_write_role: {<this project's folder>: [shop_my]}" in text
    assert "use this user anyway" in text
    assert "config.yaml), not DATA.md" in text
    assert "TQ_DSN" in text
    # No table, user or role names in what the user can do.
    problems = "\n".join(line for line in text.splitlines()
                         if line.startswith("  - "))
    assert "orders" not in problems and shop.suffix not in problems


def test_role_kinds_are_told_apart(shop):
    """Direct grants stay direct; a role's grants say 'through its roles',
    whether the role is a default, another role's, or not active at all."""
    for who in ("defrole", "nested", "inactive"):
        a = _open(shop, who, allow=True)
        try:
            assert a.allow_write_role
            assert a.role.problems == (
                "it can change data (INSERT, UPDATE) on 1 table, through "
                "its roles",), who
        finally:
            a.close()
    a = _open(shop, "tblwrite", allow=True)
    try:
        assert a.role.problems == ("it can change data (INSERT) on 1 table",)
    finally:
        a.close()


@pytest.mark.skipif(os.environ.get("TRUEQUERY_TEST_MYSQL_GLOBALS") != "1",
                    reason="sets GLOBAL mandatory_roles, which would refuse "
                           "every other test run's read-only user on the "
                           "same server meanwhile; set "
                           "TRUEQUERY_TEST_MYSQL_GLOBALS=1 on a server "
                           "only this run uses (CI does)")
def test_mandatory_role_is_refused(shop):
    """`mandatory_roles` gives a role to every user, read-only ones too."""
    before = shop.run_admin(["SELECT @@GLOBAL.mandatory_roles"])[0][0][0]
    shop.run_admin([f"SET GLOBAL mandatory_roles = '{shop.writer}'"])
    try:
        with pytest.raises(errors.RoleRefused) as info:
            _open(shop, "ro")
        assert "through its roles, including the server's mandatory_roles" \
            in str(info.value)
    finally:
        shop.run_admin(["SET GLOBAL mandatory_roles = %s" % (
            "'" + str(before or "").replace("'", "''") + "'")])
    a = _open(shop, "ro")
    a.close()


def test_session_is_read_only_and_back_to_default_roles(shop):
    a = _open(shop, "ro")
    try:
        with a._con.cursor() as cur:
            cur.execute("SELECT @@SESSION.transaction_read_only, "
                        "@@SESSION.autocommit, @@SESSION.time_zone, "
                        "CURRENT_ROLE()")
            ro, auto, tz, role = cur.fetchone()
        assert (int(ro), int(auto), tz, role) == (1, 0, "+00:00", "NONE")
        from pymysql.constants import CLIENT
        assert not a._con.client_flag & CLIENT.MULTI_STATEMENTS
        assert not a._con._local_infile
    finally:
        a.close()


def test_sql_mode_quotes_are_reset(shop):
    """ANSI_QUOTES and NO_BACKSLASH_ESCAPES change how the server reads
    strings; the session drops them so it reads text as the gate does."""
    from truequery.adapters import mysql as MY
    assert MY._sql_mode_for_gate(
        "ANSI_QUOTES,STRICT_TRANS_TABLES,NO_BACKSLASH_ESCAPES,ANSI") == \
        "STRICT_TRANS_TABLES"


def test_allowed_write_user_still_cannot_write(shop):
    """The second layer alone: past the gate, the read-only transaction
    refuses writes even for the admin."""
    a = _open(shop, "super", allow=True)
    try:
        for sql in (f"DELETE FROM {shop.db}.orders",
                    f"UPDATE {shop.db}.orders SET amount = 0",
                    f"CREATE TABLE {shop.db}.zz (a INT)",
                    "CREATE TEMPORARY TABLE zz (a INT)",
                    f"SELECT * FROM {shop.db}.orders FOR UPDATE",
                    f"LOCK TABLES {shop.db}.orders WRITE"):
            with a._con.cursor() as cur:  # past the gate, straight to the server
                cur.execute("START TRANSACTION READ ONLY")
                with pytest.raises(Exception) as info:
                    cur.execute(sql)
                a._con.rollback()
            # ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION
            assert errors.error_code(info.value) == "1792", sql
    finally:
        a.close()
    assert shop.run_admin([f"SELECT COUNT(*) FROM {shop.db}.orders"])[0] == ((6,),)


def test_driver_refuses_several_statements(shop, monkeypatch):
    """Multi-statements are off in the driver: with the gate off, the
    server reads `SELECT 1; DELETE …` as one statement and refuses it."""
    import truequery.adapters.mysql as MY
    a = _open(shop, "super", allow=True)
    try:
        monkeypatch.setattr(MY, "check_readonly",
                            lambda sql, d, **kw: sql_gate.GateResult(True, "test"))
        monkeypatch.setattr(MY, "text_to_run", lambda sql, d: sql)
        with pytest.raises(errors.QueryFailed) as info:
            a.execute_readonly(f"SELECT 1; DELETE FROM {shop.db}.orders")
        assert info.value.code == "1064"
    finally:
        a.close()
    assert shop.run_admin([f"SELECT COUNT(*) FROM {shop.db}.orders"])[0] == ((6,),)


@pytest.mark.parametrize("sql", [
    "SELECT 1 /*! INTO OUTFILE '/tmp/tq_x' */",
    "SELECT 1 /*!50000 , SLEEP(5) */",
    "SELECT /*+ MAX_EXECUTION_TIME(100000000) */ COUNT(*) FROM orders",
    "SELECT * FROM orders INTO OUTFILE '/tmp/tq_x'",
    "SELECT * FROM orders INTO DUMPFILE '/tmp/tq_x'",
    "SELECT amount INTO @x FROM orders LIMIT 1",
    "SELECT * FROM orders FOR UPDATE",
    "SELECT * FROM orders FOR SHARE",
    "SELECT * FROM orders LOCK IN SHARE MODE",
    "SELECT LOAD_FILE('/etc/passwd')",
    "SELECT GET_LOCK('tq', 0)",
    "SELECT RELEASE_LOCK('tq')",
    "SELECT SLEEP(1)",
    "SELECT BENCHMARK(1000000, MD5('a'))",
    "SELECT @x := amount FROM orders",
    "HANDLER orders OPEN",
    "CALL sys.ps_truncate_all_tables(FALSE)",
    "DO SLEEP(1)",
    "SET SESSION transaction_read_only = 0",
    "SELECT 1; DELETE FROM orders",
    "SELECT 1 --1 INTO OUTFILE '/tmp/tq_x'",
])
def test_gate_refuses_before_the_server(shop, sql, monkeypatch):
    a = _open(shop, "ro")
    try:
        sent = []
        real_cursor = a._con.cursor
        monkeypatch.setattr(a._con, "cursor",
                            lambda *k, **kw: sent.append(1) or real_cursor(*k, **kw))
        with pytest.raises(errors.QueryRefused):
            a.execute_readonly(sql)
        assert sent == []
    finally:
        a.close()


def test_comments_never_reach_the_server(shop):
    """The server gets the gate's text: comments dropped, `--` spaced."""
    a = _open(shop, "ro")
    try:
        res = a.execute_readonly("SELECT 1--1 AS x # no\n -- nor this\n;")
        assert res.rows == ((2,),)
    finally:
        a.close()


def test_max_execution_time_holds(shop):
    a = _open(shop, "ro")
    try:
        started = time.monotonic()
        with pytest.raises(errors.QueryTimeout) as info:
            a.execute_readonly(mysql_shop.SLOW_SQL, timeout_ms=300)
        assert info.value.code == "3024"  # ER_QUERY_TIMEOUT
        assert time.monotonic() - started < 5
        assert _running(shop, shop.user["ro"]) == 0
        # The connection still works after a timeout.
        assert a.execute_readonly("SELECT 1").rows == ((1,),)
    finally:
        a.close()


def test_watchdog_kills_a_query_the_server_lets_run(shop, monkeypatch):
    """With the server's cap off, the client-side watchdog stops the query
    with KILL QUERY from a second connection: nothing is left running."""
    import truequery.adapters.mysql as MY
    monkeypatch.setattr(MY.MySQLAdapter, "_server_cap_ms",
                        staticmethod(lambda ms: 0))
    monkeypatch.setattr(MY, "KILL_GRACE_S", 0.2)
    a = _open(shop, "ro")
    try:
        started = time.monotonic()
        with pytest.raises(errors.QueryTimeout) as info:
            a.execute_readonly(mysql_shop.SLOW_SQL, timeout_ms=300)
        assert info.value.code == "1317"  # ER_QUERY_INTERRUPTED
        assert time.monotonic() - started < 5
        assert _running(shop, shop.user["ro"]) == 0
        assert a.execute_readonly("SELECT 1").rows == ((1,),)
    finally:
        a.close()


def test_socket_timeout_kills_the_connection(shop, monkeypatch):
    """Last resort: the socket times out first; the adapter kills its own
    connection from a second one, so the server stops the query."""
    import truequery.adapters.mysql as MY
    monkeypatch.setattr(MY.MySQLAdapter, "_server_cap_ms",
                        staticmethod(lambda ms: 0))
    monkeypatch.setattr(MY, "KILL_GRACE_S", 60)
    monkeypatch.setattr(MY, "SOCKET_GRACE_S", 0.1)
    a = _open(shop, "ro", timeout_ms=300)
    try:
        with pytest.raises(errors.QueryTimeout, match="connection was closed"):
            a.execute_readonly(mysql_shop.SLOW_SQL, timeout_ms=300)
        for _ in range(50):
            if _running(shop, shop.user["ro"]) == 0:
                break
            time.sleep(0.1)
        assert _running(shop, shop.user["ro"]) == 0
        with pytest.raises(errors.AdapterError, match="closed"):
            a.execute_readonly("SELECT 1")
    finally:
        a.close()


def test_interrupted_sleep_is_not_an_answer(shop, monkeypatch):
    """MySQL stops SLEEP() at max_execution_time and returns 1 without an
    error: past the cap, the adapter doesn't trust the answer."""
    import truequery.adapters.mysql as MY
    monkeypatch.setattr(MY, "check_readonly",
                        lambda sql, d, **kw: sql_gate.GateResult(True, "test"))
    a = _open(shop, "ro")
    try:
        with pytest.raises(errors.QueryTimeout):
            a.execute_readonly("SELECT SLEEP(3)", timeout_ms=300)
    finally:
        a.close()


def test_errors_keep_the_number_and_drop_values(shop):
    a = _open(shop, "ro")
    try:
        cases = [
            ("SELECT JSON_EXTRACT(email, '$') FROM customers", "3141"),
            ("SELECT * FROM customers WHERE email = 'alice@example.com' "
             "ORDER BY nope", "1054"),
            ("SELECT * FROM customers WHERE email = 'ann@example.com' "
             "GROUP BY", "1064"),
        ]
        for sql, code in cases:
            with pytest.raises(errors.QueryFailed) as info:
                a.execute_readonly(sql)
            text = str(info.value)
            assert info.value.code == code and f"[{code}]" in text
            assert "example.com" not in text and "ann" not in text
            assert "alice" not in text
    finally:
        a.close()


@pytest.mark.parametrize("in_txn", [False, True])
def test_a_huge_result_is_streamed_and_stopped_at_the_row_cap(shop, in_txn):
    """A billion rows and no LIMIT: the rows past the cap are never read
    into memory, the server stops sending them, and the next query on the
    same connection (and in the same snapshot) runs normally."""
    import contextlib
    a = _open(shop, "ro", timeout_ms=20_000)
    try:
        ctx = a.transaction() if in_txn else contextlib.nullcontext()
        with ctx:
            start = time.monotonic()
            res = a.execute_readonly(
                "SELECT a.n, b.n AS m, c.n AS k, REPEAT('x', 200) AS pad "
                "FROM numbers a, numbers b, numbers c", max_rows=5)
            assert res.truncated and res.row_count == 5
            assert time.monotonic() - start < 5
            assert _running(shop, shop.user["ro"]) == 0
            assert a.execute_readonly("SELECT COUNT(*) FROM orders").rows == ((6,),)
    finally:
        a.close()


def test_row_cap_and_introspection(shop):
    a = _open(shop, "ro")
    try:
        res = a.execute_readonly("SELECT * FROM order_items", max_rows=3)
        assert res.truncated and res.row_count == 3
        metas = {t.relation: t for t in a.introspect_schema(schema=shop.db)}
        cust = metas[f"{shop.db}.customers"]
        assert cust.primary_key == ("id",) and cust.unique_keys == (("email",),)
        cols = {c.name: c for c in cust.columns}
        assert cols["signed_up"].time_zone == "UTC"
        assert cols["signed_up"].native_type == "timestamp"
        assert cols["last_seen"].time_zone is None
        assert cols["last_seen"].logical_type == "timestamp"
        assert cols["credit"].logical_type == "number" and cols["credit"].nullable
        assert cols["email"].logical_type == "string" and not cols["email"].nullable
        assert metas[f"{shop.db}.order_items"].primary_key == ("order_id", "sku")
        assert metas[f"{shop.db}.raw_clicks"].primary_key == ()
        assert a.resolve_relation("orders") == f"{shop.db}.orders"
        assert a.resolve_relation(f"`{shop.db}`.`orders`") == f"{shop.db}.orders"
        assert a.resolve_relation("nope") is None
        # No other database leaks into the catalog it reads.
        assert all(m.relation.startswith(shop.db + ".")
                   for m in a.introspect_schema())
    finally:
        a.close()


def test_one_snapshot_for_a_transaction(shop):
    a = _open(shop, "ro")
    try:
        with a.transaction():
            before = a.execute_readonly("SELECT COUNT(*) FROM raw_clicks").rows
            shop.run_admin([f"INSERT INTO {shop.db}.raw_clicks VALUES "
                            "(9, '/x', '2025-01-01T00:00:00Z')"])
            # A failing query doesn't end the transaction or its snapshot.
            with pytest.raises(errors.QueryFailed):
                a.execute_readonly("SELECT nope FROM raw_clicks")
            after = a.execute_readonly("SELECT COUNT(*) FROM raw_clicks").rows
        assert before == after == ((3,),)
        assert a.execute_readonly("SELECT COUNT(*) FROM raw_clicks").rows == ((4,),)
    finally:
        shop.run_admin([f"DELETE FROM {shop.db}.raw_clicks WHERE user_id = 9"])
        a.close()


def test_missing_dsn_variable_names_it_not_a_value():
    pytest.importorskip("pymysql")
    from truequery.adapters import mysql as MY
    with pytest.raises(errors.AdapterError, match="TQ_NOPE isn't set"):
        MY.open_connection("x", {"kind": "mysql", "dsn_env": "TQ_NOPE"},
                           environ={})


def test_bad_password_is_scrubbed(shop):
    from truequery.adapters import mysql as MY
    dsn = shop.dsn("ro").replace("@", "x@", 1)
    with pytest.raises(errors.AdapterError) as info:
        MY.open_connection("x", {"kind": "mysql", "dsn_env": "D"},
                           environ={"D": dsn})
    text = str(info.value)
    assert text.startswith("can't connect: OperationalError [1045]")
    assert shop.user["ro"] not in text


def test_every_builtin_the_gate_allows_exists_on_this_server(shop):
    """The live form of tools/data/mysql-builtins/probe-*.tsv: on this
    server, every name the gate lets through for its version is a native
    function (or grammar), never "FUNCTION does not exist" (1305), which
    would mean a stored or loadable function of that name could answer.
    Side-effect functions, which the gate refuses anyway, aren't called.
    The component functions (MD5, SHA, SHA1: in the server before 9.6, in
    the classic_hashing component from 9.6) may answer 1305 on 9.6 and
    later when the component isn't installed."""
    a = _open(shop, "ro")
    try:
        version = a.server_version
    finally:
        a.close()
    parsed = sql_gate._version(version)
    moved = parsed is None or parsed >= (9, 6, 0)
    names = sorted(n for n in sql_gate.mysql_builtins_for(version)
                   if not sql_gate._matches(n.lower(), sql_gate._FUNCS_MYSQL))
    assert len(names) > 300
    pymysql = mysql_shop.pymysql_or_skip()
    con = shop._admin(shop.db)
    missing = []
    try:
        with con.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM information_schema.ROUTINES "
                        "WHERE ROUTINE_SCHEMA = DATABASE()")
            assert cur.fetchone() == (0,)
            # no loadable function could answer for a missing built-in
            cur.execute("SELECT COUNT(*) FROM mysql.func")
            assert cur.fetchone() == (0,)
            for name in names:
                try:
                    cur.execute(f"SELECT {name}()")
                    cur.fetchall()
                except pymysql.err.MySQLError as exc:
                    if exc.args and exc.args[0] == 1305 and not (
                            moved and name in mysql_builtins.COMPONENT_FUNCTIONS):
                        missing.append(name)
    finally:
        con.close()
    assert not missing, (version, missing)
    # The names the issue was about, through the adapter itself.
    a = _open(shop, "ro")
    try:
        calls = ["SHA2('a', 256)", "INET6_NTOA(INET6_ATON('::1'))",
                 "IS_IPV6('::1')", "GTID_SUBSET('', '')"]
        if not moved:
            calls += ["MD5('a')", "SHA1('a')", "SHA('a')"]
        res = a.execute_readonly("SELECT " + ", ".join(calls))
        assert len(res.rows) == 1
    finally:
        a.close()
