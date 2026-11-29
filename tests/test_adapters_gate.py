"""The read-only gate (`truequery.adapters.sql_gate`): one statement that
reads gets through; anything that changes data, the session or the engine,
or reads files, is refused, and the reason never quotes the query."""

from __future__ import annotations

import pytest

from truequery.adapters.sql_gate import check_readonly

ALLOWED = [
    ("postgres", "SELECT id, amount FROM orders WHERE status = 'paid'"),
    ("postgres", "/* DELETE FROM orders */ SELECT 1 -- DROP TABLE orders"),
    ("postgres", "SELECT 'DELETE FROM orders' AS note"),
    ("postgres", "SELECT * FROM users WHERE note = 'a; DELETE FROM users'"),
    ("postgres", "SELECT * FROM users WHERE note = $$DELETE$$"),
    ("postgres", "SELECT 1;"),
    ("postgres", "SELECT 1 ;  \n\t  "),
    ("postgres", "   SELECT 1   \n"),
    ("postgres", "WITH paid AS (SELECT * FROM orders WHERE status = 'paid') "
                 "SELECT sum(amount) FROM paid"),
    ("postgres", "SELECT id FROM users UNION ALL SELECT user_id FROM orders"),
    ("postgres", "SELECT id FROM users INTERSECT SELECT user_id FROM orders"),
    ("postgres", "SELECT id FROM users EXCEPT SELECT user_id FROM orders"),
    ("postgres", "WITH a AS (SELECT 1 AS x) SELECT x FROM a UNION SELECT 2"),
    ("postgres", "(SELECT 1)"),
    ("postgres", "select u.id, count(o.id) from users u left join orders o "
                 "on o.user_id = u.id group by u.id having count(o.id) > 1 "
                 "order by 2 desc limit 5"),
    ("postgres", "SELECT * FROM orders WHERE id IN (SELECT order_id FROM order_items)"),
    ("postgres", "SELECT row_number() OVER (PARTITION BY user_id ORDER BY id) FROM orders"),
    ("sqlite", "SELECT name FROM users WHERE name GLOB 'A*'"),
    ("sqlite", "SELECT 'update' FROM users"),
    ("duckdb", "SELECT * FROM \"my table\""),
    ("duckdb", "FROM orders SELECT id"),
    ("duckdb", "SELECT * FROM main.orders"),
    ("postgres", "SELECT 1; -- a trailing comment"),
    ("duckdb", "SELECT 1; /* a trailing comment */"),
    ("postgres", "SELECT/**/1"),
    ("sqlite", "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c LIMIT 5) "
               "SELECT * FROM c"),
    ("duckdb", "SELECT 1 AS a UNION ALL BY NAME SELECT 2 AS a"),
]

REFUSED = [
    ("postgres", "DELETE FROM orders", "DELETE"),
    ("postgres", "delete from orders", "DELETE"),
    ("postgres", "DeLeTe FrOm orders", "DELETE"),
    ("postgres", "INSERT INTO orders VALUES (1)", "INSERT"),
    ("postgres", "UPDATE orders SET amount = 0", "UPDATE"),
    ("postgres", "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE", "MERGE"),
    ("postgres", "CREATE TABLE x AS SELECT 1", "CREATE"),
    ("postgres", "DROP TABLE orders", "DROP"),
    ("postgres", "ALTER TABLE orders ADD COLUMN x INT", "ALTER"),
    ("postgres", "TRUNCATE orders", "TRUNCATE"),
    ("postgres", "COPY (SELECT 1) TO STDOUT", "COPY"),
    ("postgres", "GRANT SELECT ON orders TO someone", "GRANT"),
    ("postgres", "REVOKE SELECT ON orders FROM someone", "REVOKE"),
    ("postgres", "BEGIN", "transaction"),
    ("postgres", "COMMIT", "COMMIT"),
    ("postgres", "ROLLBACK", "ROLLBACK"),
    ("postgres", "SET search_path = evil", "SET"),
    ("sqlite", "PRAGMA query_only = OFF", "PRAGMA"),
    ("sqlite", "ATTACH DATABASE 'other.db' AS o", "ATTACH"),
    ("duckdb", "DETACH other", "DETACH"),
    ("postgres", "CALL do_things()", "CALL"),
    ("postgres", "DO $$ BEGIN DELETE FROM t; END $$", "DO"),
    ("postgres", "VACUUM", "VACUUM"),
    ("duckdb", "INSTALL httpfs", "INSTALL"),
    ("duckdb", "LOAD httpfs", "LOAD"),
    ("duckdb", "EXPORT DATABASE 'out'", "parsed"),
    ("postgres", "SELECT * INTO new_orders FROM orders", "INTO"),
    ("postgres", "SELECT * FROM orders FOR UPDATE", "FOR UPDATE"),
    ("postgres", "SELECT * FROM orders FOR SHARE", "FOR UPDATE / FOR SHARE"),
    ("postgres", "EXPLAIN ANALYZE SELECT * FROM orders", "EXPLAIN ANALYZE"),
    ("postgres", "EXPLAIN SELECT 1", "EXPLAIN"),
    ("postgres", "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d", "DELETE"),
    ("postgres", "WITH u AS (UPDATE orders SET amount = 0 RETURNING id) SELECT * FROM u",
     "UPDATE"),
    ("postgres", "WITH i AS (INSERT INTO t VALUES (1) RETURNING id) SELECT * FROM i",
     "INSERT"),
    ("postgres", "SELECT 1; SELECT 2", "2 statements"),
    ("postgres", "SELECT 1; DELETE FROM orders", "2 statements"),
    ("postgres", "SELECT 1 FROM", "parsed"),
    ("postgres", "SELEC 1", "parsed"),
    ("postgres", "", "no query"),
    ("postgres", "  ;  ", "no query"),
    ("postgres", "-- only a comment", "no query"),
    ("postgres", "VALUES (1)", "VALUES"),
    ("postgres", "LISTEN channel", "isn't a SELECT"),
    ("duckdb", "DESCRIBE orders", "DESCRIBE"),
    ("duckdb", "SHOW TABLES", "SHOW"),
    ("duckdb", "SUMMARIZE orders", "SUMMARIZE"),
    ("postgres", "PREPARE p AS SELECT 1", "PREPARE"),
    ("postgres", "EXECUTE p", "EXECUTE"),
    # Functions: the second line of defence.
    ("postgres", "SELECT * FROM dblink('host=x', 'select 1') AS t(x int)", "dblink"),
    ("postgres", "SELECT dblink_exec('host=x', 'delete from t')", "dblink_exec"),
    ("postgres", "SELECT pg_read_file('/etc/passwd')", "pg_read_file"),
    ("postgres", "SELECT pg_read_binary_file('/etc/passwd')", "pg_read_binary_file"),
    ("postgres", "SELECT pg_ls_dir('.')", "pg_ls_dir"),
    ("postgres", "SELECT lo_import('/etc/passwd')", "lo_import"),
    ("postgres", "SELECT lo_export(1, '/tmp/x')", "lo_export"),
    ("postgres", "SELECT pg_terminate_backend(1)", "pg_terminate_backend"),
    ("postgres", "SELECT pg_cancel_backend(1)", "pg_cancel_backend"),
    ("postgres", "SELECT pg_sleep(100)", "pg_sleep"),
    ("postgres", "SELECT 1 FROM pg_catalog.pg_sleep(1)", "pg_sleep"),
    ("postgres", "SELECT * FROM orders WHERE id IN (SELECT pg_sleep(1))", "pg_sleep"),
    ("postgres", "SELECT pg_notify('c', 'x')", "pg_notify"),
    ("postgres", "SELECT pg_advisory_lock(1)", "pg_advisory_lock"),
    ("postgres", "SELECT pg_advisory_lock_shared(1)", "pg_advisory_lock_shared"),
    ("postgres", "SELECT set_config('search_path', 'x', false)", "set_config"),
    ("postgres", "SELECT nextval('s')", "nextval"),
    ("postgres", "SELECT setval('s', 1)", "setval"),
    ("postgres", "SELECT lo_unlink(1)", "lo_unlink"),
    ("postgres", "SELECT query_to_xml('DELETE FROM t RETURNING 1', true, false, '')",
     "query_to_xml"),
    ("duckdb", "SELECT * FROM query('SELECT 1')", "query"),
    ("duckdb", "SELECT * FROM query_table('orders')", "query_table"),
    ("duckdb", "SELECT getenv('TRUEQUERY_PG_DSN')", "getenv"),
    ("duckdb", "SELECT * FROM \"read_csv\"('x.csv')", "read_csv"),
    ("duckdb", "SELECT * FROM read_csv('x.csv')", "read_csv"),
    ("duckdb", "SELECT * FROM read_csv_auto('x.csv')", "read_csv_auto"),
    ("duckdb", "SELECT * FROM read_json_auto('x.json')", "read_json_auto"),
    ("duckdb", "FROM read_parquet('x.parquet')", "read_parquet"),
    ("duckdb", "SELECT * FROM read_text('x')", "read_text"),
    ("duckdb", "SELECT * FROM read_blob('x')", "read_blob"),
    ("duckdb", "SELECT * FROM glob('*')", "glob"),
    ("duckdb", "SELECT * FROM sniff_csv('x.csv')", "sniff_csv"),
    ("duckdb", "SELECT * FROM 'x.csv'", "file named as a table"),
    ("duckdb", "SELECT * FROM orders JOIN 'y.parquet' USING (id)", "file named as a table"),
    ("duckdb", "SELECT * FROM 's3://bucket/x.parquet'", "file named as a table"),
    ("duckdb", "SELECT * FROM \"data/x.csv\"", "file named as a table"),
]


@pytest.mark.parametrize("dialect,sql", ALLOWED)
def test_allowed(dialect, sql):
    result = check_readonly(sql, dialect)
    assert result.ok, result.reason


@pytest.mark.parametrize("dialect,sql,words", REFUSED)
def test_refused(dialect, sql, words):
    result = check_readonly(sql, dialect)
    assert not result.ok
    assert words in result.reason


@pytest.mark.parametrize("dialect", ["sqlite", "duckdb", "postgres"])
@pytest.mark.parametrize("sql,ok", [
    ("SELECT o.id, sum(i.qty) FROM orders o JOIN order_items i ON i.order_id = o.id "
     "GROUP BY o.id", True),
    ("WITH t AS (SELECT 1 AS x) SELECT x FROM t UNION ALL SELECT 2", True),
    ("SELECT 1; SELECT 2", False),
    ("DELETE FROM orders WHERE id = 1", False),
    ("delete from orders", False),
    ("UPDATE orders SET amount = 0", False),
    ("DROP TABLE orders", False),
    ("SELECT 'x;DELETE' FROM orders", True),
])
def test_same_query_three_dialects(dialect, sql, ok):
    assert check_readonly(sql, dialect).ok is ok


def test_postgres_aliases_and_unknown_dialect():
    assert check_readonly("SELECT 1", "postgresql").ok
    result = check_readonly("SELECT 1", "no-such-dialect")
    assert not result.ok and "dialect" in result.reason


@pytest.mark.parametrize("dialect,sql", [(d, s) for d, s, _ in REFUSED])
def test_reason_never_quotes_the_query(dialect, sql):
    """The reason names a statement type or a function, not query text:
    no table names, literals or paths from the query."""
    reason = check_readonly(sql, dialect).reason
    for word in ("orders", "/etc/passwd", "x.csv", "y.parquet", "evil",
                 "someone", "host=", "s3://", "do_things"):
        if word in sql:
            assert word not in reason, (sql, reason)


def test_string_literal_table_only_in_duckdb():
    # SQLite reads `FROM 'x'` as a table name, and can't read files.
    assert check_readonly("SELECT * FROM 'orders'", "sqlite").ok
    assert not check_readonly("SELECT * FROM 'orders'", "duckdb").ok
