"""The read-only gate refuses Postgres's server administration and file
access functions (Postgres 16 docs, "System Administration Functions"
and "Generic File Access Functions", plus the statistics resets), in any
spelling, and still lets the ordinary functions that share a prefix
through."""

from __future__ import annotations

import pytest

from truequery.adapters.sql_gate import check_readonly

REFUSED = [
    # Generic File Access Functions
    "pg_stat_file('/etc/passwd')", "pg_ls_dir('.')", "pg_ls_logdir()",
    "pg_ls_waldir()", "pg_ls_logicalmapdir()", "pg_ls_logicalsnapdir()",
    "pg_ls_replslotdir('s')", "pg_ls_archive_statusdir()", "pg_ls_tmpdir()",
    "pg_read_file('x')", "pg_read_binary_file('x')",
    # Server Signaling Functions
    "pg_cancel_backend(1)", "pg_terminate_backend(1)", "pg_reload_conf()",
    "pg_rotate_logfile()", "pg_log_backend_memory_contexts(1)",
    # Backup Control Functions
    "pg_create_restore_point('r')", "pg_backup_start('b')", "pg_backup_stop()",
    "pg_switch_wal()",
    # Recovery Control Functions
    "pg_promote()", "pg_wal_replay_pause()", "pg_wal_replay_resume()",
    # Snapshot Synchronization Functions
    "pg_export_snapshot()", "pg_log_standby_snapshot()",
    # Replication Management Functions
    "pg_create_physical_replication_slot('s')",
    "pg_create_logical_replication_slot('s', 'test_decoding')",
    "pg_drop_replication_slot('s')", "pg_copy_physical_replication_slot('a', 'b')",
    "pg_copy_logical_replication_slot('a', 'b')",
    "pg_logical_slot_get_changes('s', NULL, NULL)",
    "pg_logical_slot_peek_changes('s', NULL, NULL)",
    "pg_logical_slot_get_binary_changes('s', NULL, NULL)",
    "pg_logical_slot_peek_binary_changes('s', NULL, NULL)",
    "pg_replication_slot_advance('s', '0/0')",
    "pg_replication_origin_create('o')", "pg_replication_origin_drop('o')",
    "pg_replication_origin_session_setup('o')",
    "pg_replication_origin_advance('o', '0/0')",
    "pg_logical_emit_message(true, 'p', 'm')",
    # Index Maintenance Functions
    "brin_summarize_new_values('i')", "brin_summarize_range('i', 0)",
    "brin_desummarize_range('i', 0)", "gin_clean_pending_list('i')",
    # Statistics resets (Monitoring Database Activity)
    "pg_stat_reset()", "pg_stat_reset_shared('bgwriter')",
    "pg_stat_reset_single_table_counters(1)", "pg_stat_reset_slru(NULL)",
    "pg_stat_reset_replication_slot(NULL)", "pg_stat_reset_subscription_stats(NULL)",
    "pg_stat_statements_reset()",
    # Large objects and other servers
    "lo_import('/etc/passwd')", "lo_export(1, '/tmp/x')", "lo_get(1)",
    "dblink('host=x', 'SELECT 1')", "dblink_exec('SELECT 1')",
    # adminpack (an extension that writes server files)
    "pg_file_write('f', 'x', false)", "pg_file_unlink('f')", "pg_logdir_ls()",
    # SQL given as a string, which the gate can't see into
    "ts_stat('SELECT v FROM t')", "ts_rewrite('a'::tsquery, 'SELECT a, b FROM t')",
    "crosstab('SELECT 1, 2, 3')", "crosstab3('SELECT 1')",
    "xpath_table('id', 'x', 't', '/a', 'true')",
    "pg_get_object_address('function', ARRAY['f'], '{}')",
    # other servers and sessions (pgsql-http, pg_background, dblink)
    "http_get('http://x')", "http_post('http://x', 'a', 'text/plain')",
    "http(('GET', 'http://x', NULL, NULL, NULL))",
    "pg_background_launch('DELETE FROM t')", "pg_background_result(1)",
    "dblink_connect('x')", "dblinkfoo()",
]


@pytest.mark.parametrize("call", REFUSED)
def test_admin_and_file_functions_are_refused(call):
    name = call.split("(")[0]
    for sql in (f"SELECT {call}", f"SELECT pg_catalog.{call}",
                f"SELECT {call.upper()}", f"SELECT * FROM shop.orders WHERE id = "
                f"(SELECT count(*) FROM (SELECT {call}) x)"):
        res = check_readonly(sql, "postgres")
        assert not res.ok, sql
        assert name.lower() in res.reason and "isn't allowed" in res.reason


@pytest.mark.parametrize("sql", [
    "SELECT pg_size_pretty(pg_total_relation_size('shop.orders'))",
    "SELECT pg_typeof(1)", "SELECT pg_get_viewdef('shop.v'::regclass)",
    "SELECT pg_relation_size('shop.orders')", "SELECT pg_table_size('shop.orders')",
    "SELECT pg_database_size(current_database())", "SELECT pg_column_size(1)",
    "SELECT pg_stat_get_numscans(1)", "SELECT pg_is_in_recovery()",
    "SELECT pg_current_wal_lsn()", "SELECT pg_get_constraintdef(1)",
    "SELECT pg_get_expr(adbin, adrelid) FROM pg_attrdef",
    "SELECT pg_postmaster_start_time()", "SELECT pg_backend_pid()",
    "SELECT lower(name), length(name) FROM shop.users",
    "SELECT * FROM pg_stat_activity", "SELECT * FROM pg_stat_user_tables",
    "SELECT current_setting('TimeZone')",
])
def test_ordinary_functions_that_share_a_prefix_pass(sql):
    res = check_readonly(sql, "postgres")
    assert res.ok, (sql, res.reason)


@pytest.mark.parametrize("sql", [
    r'''SELECT U&"pg\005fread_file"('/etc/passwd')''',
    r'''SELECT U&"pg_terminate_backen\0064"(pid) FROM pg_stat_activity '''
    r'''WHERE usename = current_user''',
    r'''SELECT u&"set_confi\0067"('statement_timeout', '0', false)''',
    r'''SELECT U&"pg_sleep"(10)''',
    r'''SELECT U&"d!0061ta" UESCAPE '!' FROM t''',
    r'''SELECT * FROM U&"sh\006fp".orders''',
])
def test_unicode_escaped_names_are_refused(sql):
    res = check_readonly(sql, "postgres")
    assert not res.ok, sql
    assert "U&" in res.reason


@pytest.mark.parametrize("sql", [
    "SELECT u & \"flags\" FROM t",          # a bitwise AND, with spaces
    "SELECT 'U&\"x\"' AS s",                # inside a string
    "SELECT 1 -- U&\"pg_read_file\"('x')",
    "SELECT U&'d\\0061ta' AS s",           # an escaped string, not a name
])
def test_unicode_escape_lookalikes_pass(sql):
    res = check_readonly(sql, "postgres")
    assert res.ok, (sql, res.reason)


def test_duckdb_serialized_sql_is_refused():
    res = check_readonly("SELECT json_execute_serialized_sql("
                         "json_serialize_sql('SELECT 1'))", "duckdb")
    assert not res.ok and "json_execute_serialized_sql" in res.reason
