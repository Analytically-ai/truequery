"""Precision and recall pins from the pre-release code audit.

Each case is a query the checker once got wrong. Outer joins, generators
and NOT IN guards are judged on the AST, never on the query's text.
"""
import pytest

from truequery.analyzers.sql import check_text


def _rules(sql, dialect=None, path="<input>"):
    return [f["rule"] for f in check_text(sql, dialect=dialect,
                                          path=path)["findings"]]


@pytest.mark.parametrize("sql", [
    # An inner join whose ON mentions a column named left_id / right_ref.
    "select count(*) from orders o join items i on i.left_id = o.id;",
    "select count(*) from orders o join items i on i.right_ref = o.id;",
    # LEFT SEMI / ANTI joins add no nullable rows.
    "select count(*) from orders o left semi join items i on i.order_id = o.id;",
])
def test_count_star_ignores_non_outer_joins(sql):
    assert "sql/count-star-after-left-join" not in _rules(sql, "duckdb")


def test_count_star_still_fires_on_real_left_join():
    sql = "select count(*) from orders o left join items i on i.order_id = o.id;"
    assert "sql/count-star-after-left-join" in _rules(sql)


def test_inner_join_filter_with_outer_named_column_is_fine():
    sql = ("select o.id from orders o join customers c on c.id = o.outer_ref "
           "where c.region = 'EU';")
    assert "sql/left-join-null-rejecting-where" not in _rules(sql)


def test_left_join_filter_still_fires():
    sql = ("select o.id from orders o left join customers c on c.id = o.cid "
           "where c.region = 'EU';")
    assert "sql/left-join-null-rejecting-where" in _rules(sql)


def test_table_named_like_a_generator_is_still_a_table():
    # `range` inside price_ranges once skipped the cross-join check.
    sql = "select o.id, pr.label from orders o join price_ranges pr;"
    assert "sql/accidental-cross-join" in _rules(sql)


@pytest.mark.parametrize("sql,dialect", [
    ("select * from a, unnest(a.arr) as u(x);", "duckdb"),
    ("select * from a join generate_series(1, 3) g on true;", "duckdb"),
    ("select * from a, lateral flatten(input => a.v) f;", "snowflake"),
    # BigQuery implicit UNNEST of an array column of the left table.
    ("select c.id, x.url from contracts c, c.attachments as x;", "bigquery"),
    ("select x.url from contracts, contracts.attachments as x;", "bigquery"),
])
def test_generators_are_not_cross_joins(sql, dialect):
    assert "sql/accidental-cross-join" not in _rules(sql, dialect)


def test_not_in_guard_inside_or_is_no_guard():
    sql = ("select id from customers where id not in (select customer_id "
           "from orders where customer_id is not null or status = 'x');")
    assert "sql/not-in-nullable-subquery" in _rules(sql)


def test_not_in_guard_as_conjunct_is_a_guard():
    sql = ("select id from customers where id not in (select customer_id "
           "from orders where customer_id is not null and status = 'x');")
    assert "sql/not-in-nullable-subquery" not in _rules(sql)


@pytest.mark.parametrize("dialect", ["duckdb", "mysql", "bigquery",
                                     "snowflake"])
def test_slash_is_true_division_in_these_dialects(dialect):
    assert "sql/integer-division-truncation" not in _rules(
        "select 1 / 2 as half;", dialect)


@pytest.mark.parametrize("dialect", [None, "postgres", "sqlite", "tsql"])
def test_slash_truncates_in_these_dialects(dialect):
    assert "sql/integer-division-truncation" in _rules(
        "select 1 / 2 as half;", dialect)


def test_explicit_integer_division_operator_fires():
    assert "sql/integer-division-truncation" in _rules(
        "select 5 // 2 as q;", "duckdb")


@pytest.mark.parametrize("sql", [
    "select status, count(*) from orders group by 1;",
    "select o.status as s, count(*) from orders o group by s;",
    "select o.status, count(*) from orders o group by status;",
])
def test_group_by_positions_and_aliases(sql):
    assert "sql/group-by-bare-column" not in _rules(sql, "mysql")


def test_group_by_bare_column_still_fires():
    sql = "select status, region, count(*) from orders group by status;"
    assert "sql/group-by-bare-column" in _rules(sql, "mysql")


@pytest.mark.parametrize("dialect", [None, "bigquery", "spark", "databricks",
                                     "sqlite", "clickhouse", "snowflake"])
def test_comma_join_without_predicate_fires_in_every_dialect(dialect):
    # Some dialects parse a comma join into the same tree as CROSS JOIN.
    sql = "select a.id from accounts a, orders o;"
    assert "sql/accidental-cross-join" in _rules(sql, dialect)


@pytest.mark.parametrize("dialect", [None, "bigquery", "spark", "sqlite"])
def test_explicit_cross_join_is_intentional(dialect):
    sql = "select a.id from accounts a cross join (select 1 as n) d;"
    assert "sql/accidental-cross-join" not in _rules(sql, dialect)
    sql = "select a.id from accounts a cross join orders o;"
    assert "sql/accidental-cross-join" not in _rules(sql, dialect)


def test_comma_join_with_where_link_is_fine_in_bigquery():
    sql = "select a.id from accounts a, orders o where o.account_id = a.id;"
    assert "sql/accidental-cross-join" not in _rules(sql, "bigquery")


def test_non_utf8_file_is_listed_not_checked(tmp_path):
    from truequery.engine import run
    (tmp_path / "latin1.sql").write_bytes("select 'Mäx' from t;\n".encode("latin-1"))
    (tmp_path / "ok.sql").write_text("select 1;\n", encoding="utf-8")
    results = run([str(tmp_path)], str(tmp_path))
    by_name = {r.rel: r for r in results}
    assert not by_name["latin1.sql"].verified
    assert by_name["ok.sql"].verified



@pytest.mark.parametrize("sql,dialect", [
    ("insert into u (id, x) values (1, null) "
     "on conflict (id) do update set x = null;", "postgres"),
    ("insert into u (id, x) values (1, null) "
     "on duplicate key update x = null;", "mysql"),
])
def test_upsert_set_null_is_an_assignment(sql, dialect):
    assert "sql/null-equality-comparison" not in _rules(sql, dialect)


@pytest.mark.parametrize("sql", [
    "select order_id from orders join customers on customer_id = cust_id;",
    'select c.name from "orders" join customers c on orders.customer_id = c.id;',
    "select order_id from orders, customers where customer_id = cust_id;",
])
def test_unqualified_and_quoted_links_are_links(sql):
    assert "sql/accidental-cross-join" not in _rules(sql)


def test_one_sided_on_still_fires():
    sql = "select * from orders o join customers c on o.flag = 1;"
    assert "sql/accidental-cross-join" in _rules(sql)


def test_update_from_with_unqualified_target_column_is_linked():
    sql = ("update accounts set balance = p.amount from payments p "
           "where p.account_ref = account_no;")
    assert "sql/unguarded-update-delete" not in _rules(sql, "postgres")


def test_update_from_cartesian_names_tables_plainly():
    sql = "update accounts set balance = 0 from payments p where p.ok;"
    [finding] = [f for f in check_text(sql, dialect="postgres")["findings"]
                 if f["rule"] == "sql/unguarded-update-delete"]
    assert "U:" not in finding["why"] and "U:" not in finding["fix"]


@pytest.mark.parametrize("sql", [
    # A correlated subquery is its own scope.
    "select c.id from customers c left join orders o on o.customer_id = c.id "
    "where not exists (select 1 from refunds r where r.order_id = o.id);",
    "select c.id from customers c left join orders o on o.customer_id = c.id "
    "where coalesce(lower(o.status), 'none') = 'none';",
])
def test_left_join_null_tolerant_filters(sql):
    assert "sql/left-join-null-rejecting-where" not in _rules(sql)


def test_not_in_single_source_qualified_guard():
    sql = ("select id from customers where id not in (select o.customer_id "
           "from orders o where customer_id is not null);")
    assert "sql/not-in-nullable-subquery" not in _rules(sql)


def test_not_in_every_union_branch_must_be_guarded():
    sql = ("select id from customers where id not in ("
           "select customer_id from orders where customer_id is not null "
           "union all select customer_id from returns);")
    assert "sql/not-in-nullable-subquery" in _rules(sql)


def test_row_number_without_order_by_fires():
    sql = ("select * from (select *, row_number() over (partition by "
           "customer_id) as rn from orders) x where rn = 1;")
    assert "sql/row-number-dedupe-tiebreaker" in _rules(sql)


def test_group_by_qualified_key_matches_bare_projection():
    sql = "select customer_id, count(*) from orders o group by o.customer_id;"
    assert "sql/group-by-bare-column" not in _rules(sql, "mysql")


def test_schema_named_like_alias_is_not_an_unnest_outside_bigquery():
    sql = "select s.id, c.name from sales.orders sales, sales.customers c;"
    assert "sql/accidental-cross-join" in _rules(sql, "postgres")


@pytest.mark.parametrize("path,fires", [
    ("reports/drill-down.sql", True),
    ("migrations/000157_drop_cache.down.sql", False),
    ("db/rollback/cache.sql", False),
])
def test_down_migration_paths(path, fires):
    assert ("sql/unguarded-update-delete"
            in _rules("delete from report_cache;", path=path)) is fires


@pytest.mark.parametrize("sql,fires", [
    ("select * from orders where ordered_at between '2025-03-01' and '2025-03-31';", True),
    ("select * from orders where created_ts between date '2025-03-01' and date '2025-03-31';", True),
    ("select * from orders where order_date between '2025-03-01' and '2025-03-31';", False),
])
def test_between_fires_on_timestamp_columns_only(sql, fires):
    assert ("sql/between-date-on-timestamp" in _rules(sql, "duckdb")) is fires


def test_cte_lookup_resolves_the_table_not_its_alias(tmp_path):
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "orders.yaml").write_text(
        "table: orders\ngrain: one row per order\nkeys: [id]\n",
        encoding="utf-8")
    path = str(tmp_path / "q.sql")
    one_to_one = ("with o1 as (select id, total from orders o where total > 0) "
                  "select c.id, count(*) from customers c "
                  "left join o1 on o1.id = c.last_order_id group by c.id;")
    fan_out = ("with o2 as (select orders.id from orders join order_items i "
               "on i.order_id = orders.id) select c.id, count(*) from customers c "
               "left join o2 on o2.id = c.last_order_id group by c.id;")
    assert "sql/count-star-after-left-join" not in _rules(one_to_one, path=path)
    assert "sql/count-star-after-left-join" in _rules(fan_out, path=path)


def test_keys_are_not_borrowed_from_unrelated_folders(tmp_path):
    from truequery import keylookup
    keylookup._CACHE.clear()
    other = tmp_path / "old_projects" / "acme" / "models"
    other.mkdir(parents=True)
    (other / "schema.yml").write_text(
        "models:\n  - name: orders\n    columns:\n      - name: customer_id\n"
        "        tests: [unique]\n", encoding="utf-8")
    sql = ("select c.id, count(*) from customers c left join orders o "
           "on o.customer_id = c.id group by c.id;")
    assert "sql/count-star-after-left-join" in _rules(
        sql, path=str(tmp_path / "q.sql"))



def test_jinja_inside_identifiers_and_strings_still_parses():
    sql = ("select case when model_type = '{{ t }}' then 1 end as is_{{ t }}_model,\n"
           "  count(*) as n\nfrom {{ ref('models') }} m\n"
           "left join {{ ref('conv') }} c on c.id = m.id\n")
    res = check_text(sql)
    assert res["verified"], res["diagnostics"]


def test_nested_jinja_in_config_string_is_one_tag():
    sql = ("{{\n  config(\n    post_hook=\"{{ insert(this, kind='nodes') }}\"\n  )\n}}\n"
           "select 1 as x\n")
    assert check_text(sql)["verified"]


# -- a join linked inside a subquery in its condition ---------------------------
CROSS = "sql/accidental-cross-join"


@pytest.mark.parametrize("on", [
    # The subquery reads f, and its result is compared with a column of a.
    "a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr)",
    "a.code NOT IN (SELECT s.code FROM s WHERE s.code IS NOT NULL AND s.yr = f.yr)",
    "f.yr IN (SELECT s.yr FROM s WHERE s.code = a.code)",
    "a.v = (SELECT MAX(s.v) FROM s WHERE s.k = f.k)",
    "a.v > (SELECT COUNT(*) FROM s WHERE s.k = f.k)",
    "(SELECT MAX(s.v) FROM s WHERE s.k = a.k) = (SELECT MAX(t.v) FROM t WHERE t.k = f.k)",
    "a.v = ANY (SELECT s.v FROM s WHERE s.k = f.k)",
    "(a.code, a.kind) IN (SELECT s.code, s.kind FROM s WHERE s.yr = f.yr)",
    "a.code IN (SELECT f.code)",
    # One row of s has to match both.
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y)",
    "NOT EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y)",
    "NOT (NOT EXISTS (SELECT * FROM s WHERE s.x = a.x AND s.y = f.y))",
    "EXISTS (SELECT 1 FROM s WHERE a.x = f.x)",
    "EXISTS (SELECT 1 FROM s WHERE x2 = a.x AND y2 = f.y)",
    "EXISTS (SELECT 1 FROM s JOIN t ON t.id = s.id WHERE s.x = a.x AND t.y = f.y)",
    "EXISTS (SELECT 1 FROM s JOIN t USING (id) WHERE s.x = a.x AND t.y = f.y)",
    "EXISTS (SELECT 1 FROM s, t WHERE t.id = s.id AND s.x = a.x AND t.y = f.y)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND (s.y = f.y OR s.y IS NULL))",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x GROUP BY s.y HAVING s.y = f.y)",
    "EXISTS (SELECT 1 FROM (SELECT q.y, q.x FROM q) d WHERE d.x = a.x AND d.y = f.y)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND (s.since <= f.d OR s.since IS NULL))",
    # Nested one level deeper, and through both branches of a UNION.
    "a.code IN (SELECT s.code FROM s WHERE s.r IN (SELECT r.id FROM r WHERE r.yr = f.yr))",
    "a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr "
    "UNION SELECT t.code FROM t WHERE t.yr = f.yr)",
    # Constants on columns that aren't the link, and a range on one that is.
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y AND s.kind = 'k')",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y AND s.y > 1)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y AND s.y IN (1, 2))",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y AND s.y = ANY(ARRAY[1, 2]))",
    "a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr AND code2 = 'k')",
    # Beside a condition on one side only.
    "a.flag = 1 AND a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr)",
])
@pytest.mark.parametrize("join", ["JOIN", "LEFT JOIN"])
def test_join_linked_inside_a_subquery(join, on):
    sql = f"SELECT a.id, f.id FROM a {join} f ON {on};"
    assert CROSS not in _rules(sql, "postgres"), sql


@pytest.mark.parametrize("sql,dialect", [
    ('SELECT 1 FROM "A" JOIN "F" ON "A".code IN '
     '(SELECT s.code FROM s WHERE s.yr = "F".yr);', "postgres"),
    ("SELECT 1 FROM `a` JOIN `f` ON `a`.`code` IN "
     "(SELECT `s`.`code` FROM `s` WHERE `s`.`yr` = `f`.`yr`);", "mysql"),
    ("WITH big AS (SELECT * FROM facts) SELECT 1 FROM accounts AS acc "
     "JOIN big ON acc.code IN (SELECT s.code FROM s WHERE s.yr = big.yr);",
     "duckdb"),
    ("SELECT 1 FROM a JOIN b ON b.id = a.b_id JOIN f ON b.code IN "
     "(SELECT s.code FROM s WHERE s.yr = f.yr);", None),
    ("SELECT 1 FROM a JOIN f ON a.tag IN (SELECT j.value FROM "
     "json_each(f.tags) AS j);", "sqlite"),
    ("SELECT 1 FROM a, f WHERE a.code IN "
     "(SELECT s.code FROM s WHERE s.yr = f.yr);", "sqlite"),
    ("UPDATE t SET x = 1 FROM a JOIN f ON a.code IN "
     "(SELECT s.code FROM s WHERE s.yr = f.yr) WHERE a.id = t.id;", "postgres"),
])
def test_join_linked_inside_a_subquery_other_forms(sql, dialect):
    assert CROSS not in _rules(sql, dialect)


@pytest.mark.parametrize("on", [
    # The subquery mentions one side, or neither.
    "a.code = '18'",
    "a.code IN (SELECT s.code FROM s)",
    "a.code IN (SELECT s.code FROM s WHERE s.yr = a.yr)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x)",
    "EXISTS (SELECT 1 FROM s WHERE s.y = f.y)",
    "EXISTS (SELECT 1 FROM s)",
    # The name inside is the subquery's own table, not the outer f.
    "a.code IN (SELECT f.code FROM s AS f WHERE f.yr = 2024)",
    "a.code IN (SELECT f.code FROM f WHERE f.yr = 2024)",
    "a.code IN (SELECT s.code FROM s WHERE s.r IN "
    "(SELECT f.id FROM r AS f WHERE f.yr = s.yr))",
    "EXISTS (SELECT 1 FROM s AS f WHERE f.x = a.x)",
    # Both sides are mentioned, and nothing ties them to each other.
    "a.code IN (SELECT s.code FROM s WHERE f.yr = 2024)",
    "a.code IN (SELECT 18 FROM s WHERE s.yr = f.yr)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND f.yr = 2024)",
    "EXISTS (SELECT 1 FROM s WHERE a.x = 1 AND f.y = 2)",
    "EXISTS (SELECT 1 FROM s, t WHERE s.x = a.x AND t.y = f.y)",
    "EXISTS (SELECT 1 FROM s CROSS JOIN t WHERE s.x = a.x AND t.y = f.y)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x OR s.y = f.y)",
    "EXISTS (SELECT 1 FROM s WHERE NOT (s.x = a.x AND s.y = f.y))",
    "EXISTS (SELECT 1 FROM s LEFT JOIN t ON t.y = f.y AND t.id = s.id "
    "WHERE s.x = a.x)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x) AND "
    "EXISTS (SELECT 1 FROM s WHERE s.y = f.y)",
    "a.flag = 1 OR EXISTS (SELECT 1 FROM s WHERE s.y = f.y)",
    # A column set to a constant links nothing: a.x = 1 with every f.y = 2.
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y AND s.x = 1 AND s.y = 2)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y AND (2 = s.y))",
    "EXISTS (SELECT 1 FROM s WHERE x2 = a.x AND y2 = f.y AND x2 = 1)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y AND y = -2)",
    "a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr AND s.yr = 2024)",
    "a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr AND s.code = 'x')",
    "EXISTS (SELECT 1 FROM s JOIN t ON t.id = s.id WHERE s.x = a.x "
    "AND t.y = f.y AND t.y = CAST('2024-01-01' AS DATE))",
    # A NULL test is a wildcard only beside a comparison of the same column.
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y OR s.deleted_at IS NULL)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND s.y = f.y OR s.y IS NULL)",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND (s.y = f.y OR s.deleted_at IS NULL))",
    "EXISTS (SELECT 1 FROM s WHERE s.x = a.x AND (s.y = f.y OR s.y IS NOT NULL))",
    "EXISTS (SELECT 1 FROM s WHERE NOT (s.x = a.x AND s.y = f.y AND s.y IS NULL))",
    # An aggregate without GROUP BY always returns a row: always true.
    "EXISTS (SELECT COUNT(*) FROM s WHERE s.x = a.x AND s.y = f.y)",
    "a.code IN (SELECT s.code FROM s WHERE s.yr = f.yr "
    "UNION SELECT t.code FROM t)",
])
@pytest.mark.parametrize("join", ["JOIN", "LEFT JOIN"])
def test_subquery_that_links_nothing_still_fires(join, on):
    sql = f"SELECT a.id, f.id FROM a {join} f ON {on};"
    assert CROSS in _rules(sql, "postgres"), sql


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite", "mysql"])
@pytest.mark.parametrize("test", ["IS NULL", "IS NOT NULL"])
def test_null_test_is_not_a_link_in_any_dialect(dialect, test):
    sql = ("SELECT a.id, f.id FROM a JOIN f ON EXISTS (SELECT 1 FROM s "
           f"WHERE s.x = a.x AND s.y = f.y OR s.deleted_at {test});")
    assert CROSS in _rules(sql, dialect)


def test_unlinked_comma_join_with_a_subquery_still_fires():
    for where in ("a.code IN (SELECT s.code FROM s)",
                  "a.code IN (SELECT f.code FROM f WHERE f.yr = 2024)",
                  "EXISTS (SELECT 1 FROM s WHERE s.x = a.x)"):
        assert CROSS in _rules(f"SELECT 1 FROM a, f WHERE {where};")


def test_subquery_link_survives_a_very_long_condition():
    ors = " OR ".join(f"s.v = {i}" for i in range(3000))
    sql = ("SELECT 1 FROM a JOIN f ON a.code IN (SELECT s.code FROM s "
           f"WHERE s.yr = f.yr AND ({ors}));")
    assert CROSS not in _rules(sql, "postgres")


def test_unparseable_subquery_join_is_not_called_clean():
    res = check_text("SELECT 1 FROM a JOIN f ON a.code IN (SELECT s.code "
                     "FROM s WHERE s.yr = ;", dialect="postgres")
    assert res["verified"] is False


# -- COUNT(*) where each outer join matches at most one row, by the SQL itself --
COUNT_STAR = "sql/count-star-after-left-join"


@pytest.mark.parametrize("item,on", [
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = c.id"),
    ("(SELECT DISTINCT o.c_id AS cid FROM o) d", "c.id = d.cid"),
    ("(SELECT DISTINCT c_id, yr FROM o) d", "d.c_id = c.id AND d.yr = c.yr"),
    ("(SELECT DISTINCT c_id, yr FROM o) d", "d.c_id = c.id AND d.yr = 2024"),
    ("(SELECT DISTINCT c_id FROM o) AS d(cid)", "d.cid = c.id"),
    ("(SELECT DISTINCT c_id FROM o) d", "(d.c_id) = c.id AND c.active = 1"),
    ("(SELECT DISTINCT c_id FROM o) d", "c_id = c.id"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id IS NOT DISTINCT FROM c.id"),
    ("(SELECT DISTINCT ON (c_id) c_id, v FROM o ORDER BY c_id, ts DESC) d",
     "d.c_id = c.id"),
    ("(SELECT c_id, SUM(v) AS total FROM o GROUP BY c_id) d", "d.c_id = c.id"),
    ("(SELECT c_id, SUM(v) FROM o GROUP BY 1) d", "d.c_id = c.id"),
    ("(SELECT o.c_id AS cid, COUNT(*) * 1.0 AS n FROM o GROUP BY c_id "
     "HAVING COUNT(*) > 1) d", "d.cid = c.id"),
    ("(SELECT LOWER(email) AS mail, MAX(v) AS v FROM o GROUP BY LOWER(email)) d",
     "d.mail = LOWER(c.email)"),
    ("(SELECT c_id, yr, MAX(v) AS v FROM o GROUP BY yr, c_id) d",
     "d.c_id = c.id AND d.yr = c.yr AND d.v > 0"),
    ("(SELECT c_id FROM o UNION SELECT c_id FROM p) d", "d.c_id = c.id"),
    ("(SELECT DISTINCT c_id, yr FROM o) d",
     "d.c_id = CAST(c.id AS INT) AND d.yr = COALESCE(c.yr, 2024)"),
    ("LATERAL (SELECT o.c_id FROM o WHERE o.c_id = c.id ORDER BY o.ts DESC "
     "LIMIT 1) d", "TRUE"),
])
def test_count_star_quiet_when_the_joined_side_is_unique(item, on):
    # d.* columns differ per case; COUNT(d.<any>) reads the joined side.
    col = {"d(cid)": "cid", "AS cid": "cid", "AS mail": "mail"}
    read = next((v for k, v in col.items() if k in item), "c_id")
    sql = (f"SELECT c.region, COUNT(*) AS n, COUNT(d.{read}) AS matched FROM c "
           f"LEFT JOIN {item} ON {on} GROUP BY c.region;")
    assert COUNT_STAR not in _rules(sql, "postgres"), sql


@pytest.mark.parametrize("sql,dialect", [
    ("WITH d AS (SELECT c_id, SUM(v) AS v FROM o GROUP BY c_id) "
     "SELECT c.region, COUNT(*), AVG(v) FROM c LEFT JOIN d ON d.c_id = c.id "
     "GROUP BY c.region;", "mysql"),
    ("WITH d (cid) AS (SELECT DISTINCT c_id FROM o) "
     "SELECT COUNT(1) FROM c LEFT JOIN d AS x ON x.cid = c.id "
     "WHERE x.cid IS NULL;", "sqlite"),
    ("WITH d AS (SELECT DISTINCT c_id FROM o) "
     "SELECT COUNT(*), COUNT(d.c_id) FROM c LEFT JOIN d USING (c_id);", "duckdb"),
    ("SELECT COUNT(*), COUNT(`d`.`c_id`) FROM c LEFT JOIN "
     "(SELECT DISTINCT `c_id` FROM `o`) `d` ON `d`.`c_id` <=> `c`.`id`;", "mysql"),
    ("SELECT COUNT(*), COUNT(d.c_id), SUM(f.v) FROM c "
     "LEFT JOIN (SELECT DISTINCT c_id FROM o) d "
     "ON d.c_id = c.id LEFT JOIN (SELECT k, MAX(v) v FROM e GROUP BY k) f "
     "ON f.k = c.k;", None),
    ("SELECT * FROM (WITH d AS (SELECT DISTINCT c_id FROM o) SELECT COUNT(*) "
     "AS n FROM c LEFT JOIN d ON d.c_id = c.id GROUP BY d.c_id) x;", "duckdb"),
])
def test_count_star_quiet_when_the_joined_side_is_unique_other_forms(sql, dialect):
    assert COUNT_STAR not in _rules(sql, dialect)


@pytest.mark.parametrize("item,on", [
    ("o", "o.c_id = c.id"),
    # Not joined on every column that makes a row unique.
    ("(SELECT DISTINCT c_id, yr FROM o) d", "d.c_id = c.id"),
    ("(SELECT c_id, yr, SUM(v) AS v FROM o GROUP BY c_id, yr) d", "d.c_id = c.id"),
    ("(SELECT c_id, SUM(v) AS v FROM o GROUP BY c_id, yr) d", "d.c_id = c.id"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id > c.id"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = c.id OR d.c_id = c.alt_id"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id IN (c.id, c.alt_id)"),
    ("(SELECT DISTINCT c_id FROM o) d", "LOWER(d.c_id) = c.id"),
    ("(SELECT DISTINCT c_id, yr FROM o) d", "d.c_id = c.id AND d.yr = d.c_id"),
    ("(SELECT DISTINCT c_id, yr FROM o) d", "d.c_id = c.id AND yr = c_id"),
    # Not unique, or the columns aren't known.
    ("(SELECT c_id FROM o) d", "d.c_id = c.id"),
    ("(SELECT DISTINCT * FROM o) d", "d.c_id = c.id"),
    ("(SELECT DISTINCT o.*, 1 AS one FROM o) d", "d.c_id = c.id AND d.one = 1"),
    ("(SELECT c_id FROM o UNION ALL SELECT c_id FROM p) d", "d.c_id = c.id"),
    ("(SELECT c_id, COUNT(DISTINCT v) AS n FROM o GROUP BY ROLLUP (c_id, yr)) d",
     "d.c_id = c.id"),
    ("(SELECT c_id, unnest(array_agg(v)) AS v FROM o GROUP BY c_id) d",
     "d.c_id = c.id"),
    # GROUP BY k is the input column k (if there is one), so the output k
    # can repeat.
    ("(SELECT c_id AS k, COUNT(*) AS n FROM o GROUP BY c_id, k) d", "d.k = c.k"),
    ("(SELECT c_id AS k, COUNT(*) AS n FROM o GROUP BY k) d", "d.k = c.k"),
    ("(SELECT LOWER(k) AS k, COUNT(*) AS n FROM o GROUP BY k) d", "d.k = c.k"),
    ("(SELECT o.v FROM o ORDER BY o.ts LIMIT 5) d", "TRUE"),
    ("(SELECT v, SUM(v) OVER () AS t FROM o) d", "d.v = c.id"),
    ("(SELECT MAX(c_id) AS c_id FROM o) d", "TRUE"),
    # Equalities that can match several rows.
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = ANY(c.ids)"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = ANY(ARRAY[c.id, c.alt_id])"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = ANY(SELECT e.k FROM e)"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = SOME(c.ids)"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = unnest(c.ids)"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = COALESCE(unnest(c.ids), 0)"),
    ("(SELECT DISTINCT c_id FROM o) d", "d.c_id = my_function(c.ids)"),
])
def test_count_star_still_fires_when_not_proved_unique(item, on):
    right = "o" if item == "o" else "d"
    sql = (f"SELECT c.id, COUNT(*) AS n, MAX({right}.c_id) AS m FROM c "
           f"LEFT JOIN {item} ON {on} GROUP BY c.id;")
    assert COUNT_STAR in _rules(sql, "postgres"), sql


@pytest.mark.parametrize("sql", [
    # A unique side nothing reads: the count is meant to count its matches.
    "SELECT c.region, COUNT(*) AS buyers FROM c LEFT JOIN (SELECT DISTINCT c_id "
    "FROM o) d ON d.c_id = c.id GROUP BY c.region;",
    "SELECT c.id, COUNT(*) FROM c LEFT JOIN (SELECT c_id, SUM(v) AS v FROM o "
    "GROUP BY c_id) d ON d.c_id = c.id AND d.v > 0 GROUP BY c.id;",
    # These names are the output alias, the USING column, another d.
    "SELECT COUNT(*) AS v FROM c LEFT JOIN (SELECT c_id, SUM(v) AS v FROM o "
    "GROUP BY c_id) d ON d.c_id = c.id ORDER BY v;",
    "SELECT c_id, COUNT(*) FROM c LEFT JOIN (SELECT DISTINCT c_id FROM o) d "
    "USING (c_id) GROUP BY c_id;",
    "SELECT COUNT(*) FROM c LEFT JOIN (SELECT DISTINCT c_id FROM o) d "
    "ON d.c_id = c.id WHERE c.x IN (SELECT d.x FROM d2 AS d);",
])
def test_count_star_still_fires_when_nothing_reads_the_joined_side(sql):
    assert COUNT_STAR in _rules(sql, "postgres"), sql


def test_count_star_on_a_very_long_sum():
    terms = " + ".join(f"SUM(s.c{i})" for i in range(700))
    sql = (f"SELECT a.id, COUNT(*), MAX(d.v) FROM a LEFT JOIN (SELECT k, {terms} "
           "AS v FROM s GROUP BY k) d ON d.k = a.k GROUP BY a.id;")
    assert COUNT_STAR not in _rules(sql, "postgres")


@pytest.mark.parametrize("sql", [
    # The unique side is the preserved one, or both sides are nullable.
    "SELECT d.c_id, COUNT(*) FROM o RIGHT JOIN (SELECT DISTINCT c_id FROM c) d "
    "ON d.c_id = o.c_id GROUP BY d.c_id;",
    "SELECT COUNT(*), COUNT(d.c_id) FROM c FULL JOIN (SELECT DISTINCT c_id FROM o) d "
    "ON d.c_id = c.id;",
    # One unique join doesn't vouch for the other.
    "SELECT c.id, COUNT(*), COUNT(d.c_id) FROM c LEFT JOIN (SELECT DISTINCT c_id "
    "FROM e) d ON d.c_id = c.id LEFT JOIN o ON o.c_id = c.id GROUP BY c.id;",
    # `d` here is a real table: the CTE d belongs to another query.
    "SELECT c.id, COUNT(*), COUNT(d.c_id) FROM c LEFT JOIN d ON d.c_id = c.id WHERE c.x IN "
    "(WITH d AS (SELECT DISTINCT c_id FROM o) SELECT c_id FROM d) GROUP BY c.id;",
    "WITH d AS (SELECT DISTINCT c_id FROM o) SELECT c.id, COUNT(*), COUNT(d.c_id) FROM c "
    "LEFT JOIN raw.d ON d.c_id = c.id GROUP BY c.id;",
    # The plain-table lookup: nothing in the SQL says i.uuid is unique.
    "SELECT m.status, COUNT(*), AVG(i.mem) FROM m LEFT JOIN i "
    "ON i.uuid = m.i_uuid GROUP BY m.status;",
])
def test_count_star_still_fires_in_look_alikes(sql):
    assert COUNT_STAR in _rules(sql, "postgres"), sql


def test_count_star_names_the_join_that_is_not_unique():
    sql = ("SELECT c.id, COUNT(*), COUNT(d.c_id) FROM c LEFT JOIN (SELECT DISTINCT c_id FROM e) "
           "d ON d.c_id = c.id LEFT JOIN o ON o.c_id = c.id GROUP BY c.id;")
    [f] = [f for f in check_text(sql)["findings"] if f["rule"] == COUNT_STAR]
    assert "COUNT(o.<key>)" in f["fix"]


# -- a side that is at most one row -------------------------------------------------
ONE_A = "m AS (SELECT COUNT(*) AS c FROM a WHERE a.k = 1)"
ONE_B = "i AS (SELECT COUNT(*) AS c, AVG(b.x) AS v FROM b WHERE b.k = 2)"


@pytest.mark.parametrize("sql", [
    # Two one-row totals side by side: the shape that fired before.
    f"WITH {ONE_A}, {ONE_B} SELECT m.c, i.c, i.v FROM m, i",
    f"WITH {ONE_A}, {ONE_B} SELECT m.c, i.c FROM m JOIN i ON TRUE",
    f"WITH {ONE_A}, {ONE_B} SELECT m.c, i.c FROM m JOIN i ON 1 = 1",
    # One side one row is enough: each row pairs with at most one row.
    f"WITH {ONE_A} SELECT t.id, m.c FROM t, m",
    f"WITH {ONE_A} SELECT t.id, m.c FROM m, t",
    "SELECT t.id, s.total FROM t, (SELECT SUM(x) AS total FROM u) s",
    "SELECT t.id, s.total FROM t JOIN (SELECT SUM(x) AS total FROM u) s "
    "ON t.flag = 1",
    # HAVING leaves 0 or 1 rows.
    "SELECT t.id, s.n FROM t, (SELECT COUNT(*) AS n FROM u HAVING COUNT(*) > 2) s",
    # LIMIT 1 and LIMIT 0, and the dialects' other spellings.
    "SELECT t.id, s.x FROM t, (SELECT x FROM u ORDER BY x DESC LIMIT 1) s",
    "SELECT t.id, s.x FROM t, (SELECT x FROM u LIMIT 0) s",
    "SELECT t.id, s.x FROM t, (SELECT x FROM u UNION SELECT y FROM w LIMIT 1) s",
    # A CTE that is only a join of one-row sides, and a CTE used twice.
    f"WITH {ONE_A}, {ONE_B}, both AS (SELECT m.c AS mc, i.c AS ic FROM m, i) "
    "SELECT t.id, both.mc FROM t, both",
    f"WITH {ONE_A} SELECT x.c, y.c FROM m AS x, m AS y",
    # A nested WITH, quoted names, a FROM-less SELECT.
    'WITH "Totals" AS (SELECT MAX(x) AS hi FROM u) SELECT t.id, "Totals".hi '
    'FROM t, "Totals"',
    "SELECT * FROM (WITH s AS (SELECT MIN(x) AS lo FROM u) "
    "SELECT t.id, s.lo FROM t, s) q",
    "SELECT t.id, k.v FROM t, (SELECT 42 AS v) k",
    # An aggregate beside a correlated subquery in WHERE: still one row.
    "SELECT t.id, s.n FROM t, (SELECT COUNT(*) AS n FROM u WHERE EXISTS "
    "(SELECT 1 FROM w WHERE w.id = u.id)) s",
])
@pytest.mark.parametrize("dialect", [None, "postgres", "duckdb", "sqlite",
                                     "mysql"])
def test_one_row_side_is_not_a_cross_join(sql, dialect):
    assert CROSS not in _rules(sql + ";", dialect), sql


@pytest.mark.parametrize("sql,dialect", [
    ("SELECT t.id, s.x FROM t, (SELECT TOP 1 x FROM u ORDER BY x) s", "tsql"),
    ("SELECT t.id, s.x FROM t, (SELECT x FROM u FETCH FIRST 1 ROW ONLY) s",
     "postgres"),
    ("SELECT t.id, s.x FROM t, (SELECT x FROM u LIMIT 5, 1) s", "mysql"),
    ("SELECT t.id, s.n FROM t, (SELECT COUNT(*) AS n FROM u) AS s",
     "bigquery"),
])
def test_one_row_side_in_other_spellings(sql, dialect):
    assert CROSS not in _rules(sql + ";", dialect), sql


@pytest.mark.parametrize("sql", [
    # A GROUP BY can return many rows (on both sides here: a grouped side
    # beside a one-row total is quiet, as either side being one row is).
    "WITH m AS (SELECT a.k, COUNT(*) AS c FROM a GROUP BY a.k), "
    "i AS (SELECT b.k, COUNT(*) AS c FROM b GROUP BY b.k) "
    "SELECT m.c, i.c FROM m, i",
    "WITH m AS (SELECT a.k, COUNT(*) AS c FROM a GROUP BY a.k) "
    "SELECT t.id, m.c FROM t, m",
    "SELECT t.id, s.c FROM t, (SELECT COUNT(*) AS c FROM u GROUP BY ()) s",
    # Plain tables on both sides.
    "SELECT a.id, b.id FROM a, b",
    "SELECT a.id, b.id FROM a JOIN b ON a.flag = 1",
    # A window or a set-returning function keeps every row.
    "SELECT t.id, s.c FROM t, (SELECT COUNT(*) OVER () AS c FROM u) s",
    "SELECT t.id, s.c FROM t, (SELECT SUM(x) OVER () AS c FROM u) s",
    "SELECT t.id, s.c FROM t, (SELECT COUNT(*) AS c, UNNEST(ARRAY[1, 2]) AS e "
    "FROM u) s",
    "SELECT t.id, s.c FROM t, (SELECT COUNT(*) AS c, "
    "generate_series(1, 3) AS e FROM u) s",
    # The aggregate is in a scalar subquery: one row per row of u.
    "SELECT t.id, s.c FROM t, (SELECT (SELECT COUNT(*) FROM w) AS c FROM u) s",
    # LIMIT more than 1, a LIMIT that isn't a number, a set operation.
    "SELECT t.id, s.x FROM t, (SELECT x FROM u LIMIT 2) s",
    "SELECT t.id, s.x FROM t, (SELECT x FROM u LIMIT :n) s",
    "SELECT t.id, s.x FROM t, (SELECT MAX(x) AS x FROM u UNION ALL "
    "SELECT MAX(y) FROM w) s",
    # A join with a table on the one-row side.
    f"WITH {ONE_A}, mt AS (SELECT m.c, t.id FROM m, t) "
    "SELECT u.id, mt.c FROM u, mt",
    # A recursive CTE: neither it nor a total reached through it counts.
    "WITH RECURSIVE r AS (SELECT COUNT(*) AS n FROM a UNION ALL "
    "SELECT n + 1 FROM r WHERE n < 3) SELECT t.id, r.n FROM t, r",
    "WITH RECURSIVE m AS (SELECT COUNT(*) AS c FROM a) "
    "SELECT t.id, m.c FROM t, m",
    "WITH RECURSIVE r AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM r "
    "WHERE n < 3), m AS (SELECT r.n FROM r LIMIT 1) SELECT t.id, m.n "
    "FROM t, m",
    # A table named like a CTE elsewhere is still a table.
    f"SELECT t.id, m.c FROM t, (WITH {ONE_A} SELECT * FROM m) q, m",
    # Two plain tables beside a one-row side.
    f"WITH {ONE_A} SELECT t.id, u.id FROM m, t, u",
])
@pytest.mark.parametrize("dialect", [None, "postgres", "duckdb"])
def test_cross_join_still_fires_without_a_one_row_side(sql, dialect):
    assert CROSS in _rules(sql + ";", dialect), sql


# A one-row side's values repeat once per row of the other side: adding
# them up beside a table counts them that often.
ONE_M = "m AS (SELECT COUNT(*) AS c FROM a WHERE a.k = 1)"


@pytest.mark.parametrize("sql", [
    f"WITH {ONE_M} SELECT SUM(m.c) FROM m, orders",
    f"WITH {ONE_M} SELECT COUNT(m.c), COUNT(*) FROM orders, m",
    f"WITH {ONE_M} SELECT o.region, SUM(m.c) FROM orders o, m GROUP BY 1",
    # Unqualified, but only the one-row side has the column.
    f"WITH {ONE_M} SELECT SUM(c) FROM m, orders",
    # A derived one-row side, and an aggregate in HAVING or ORDER BY.
    "SELECT SUM(s.total) FROM orders, (SELECT SUM(x) AS total FROM u) s",
    f"WITH {ONE_M} SELECT o.region FROM orders o, m GROUP BY o.region "
    "HAVING SUM(m.c) > 3",
    # A window aggregate over the one-row side's value repeats it too.
    f"WITH {ONE_M} SELECT o.id, SUM(m.c) OVER () FROM orders o, m",
    # A one-row side whose columns are unknown (a star): any unqualified
    # column might be its own.
    "SELECT SUM(x) FROM orders, (SELECT * FROM u LIMIT 1) s",
    # The aggregate reads only the one-row side, through an expression.
    f"WITH {ONE_M} SELECT SUM(m.c * 2) FROM orders o, m",
])
@pytest.mark.parametrize("dialect", [None, "postgres", "duckdb", "sqlite"])
def test_aggregate_over_the_one_row_side_still_fires(sql, dialect):
    assert CROSS in _rules(sql + ";", dialect), sql


@pytest.mark.parametrize("sql", [
    # No aggregate: each row of orders carries m's value once.
    f"WITH {ONE_M} SELECT o.*, m.c FROM orders o, m",
    # COUNT(*) reads no column of m; aggregates over the many side only.
    f"WITH {ONE_M} SELECT COUNT(*) FROM orders o, m",
    f"WITH {ONE_M} SELECT SUM(o.amount), m.c FROM orders o, m GROUP BY m.c",
    # Unqualified, but the one-row side doesn't have the column.
    f"WITH {ONE_M} SELECT SUM(amount) FROM orders, m",
    # Every side is one row: nothing repeats.
    "WITH tot AS (SELECT SUM(x) AS s FROM u), a AS (SELECT COUNT(*) AS n "
    "FROM v), d AS (SELECT 42 AS k) SELECT SUM(tot.s), a.n, d.k "
    "FROM tot, a, d",
    "WITH tot AS (SELECT SUM(x) AS s FROM u), a AS (SELECT COUNT(*) AS n "
    "FROM v), d AS (SELECT 42 AS k) SELECT tot.s, a.n, d.k FROM tot, a, d",
    # A FROM-less SELECT is one row.
    "SELECT o.id, k.v FROM orders o, (SELECT 42 AS v) k",
    # The column list of the one-row side is named in its alias.
    "SELECT SUM(amount) FROM orders, (SELECT COUNT(*) FROM u) AS s(n)",
    # Linked by a real predicate: not a cross join at all.
    f"WITH {ONE_M} SELECT SUM(m.c) FROM orders o JOIN m ON m.c = o.id",
])
@pytest.mark.parametrize("dialect", [None, "postgres", "duckdb", "sqlite"])
def test_one_row_side_not_aggregated_stays_quiet(sql, dialect):
    assert CROSS not in _rules(sql + ";", dialect), sql


@pytest.mark.parametrize("join", ["orders o, m", "orders o JOIN m ON TRUE",
                                  "orders o JOIN m ON o.id > 0"])
def test_one_row_side_aggregated_says_which_side_and_the_fix(join):
    sql = f"WITH {ONE_M} SELECT SUM(m.c) AS s FROM {join};"
    [f] = [f for f in check_text(sql, dialect="postgres")["findings"]
           if f["rule"] == CROSS]
    assert f["why"] == ("m is at most one row, but it has no join predicate: "
                        "its value is repeated once per row of o, and "
                        "SUM(m.c) adds up every copy")
    assert f["fix"] == ("aggregate o first and use m's value outside the "
                        "aggregate (move m.c out of SUM(m.c)), or add the "
                        "join predicate")


# Review B1: CTE chains must not take exponential time or crash.
def test_self_joined_cte_chain_is_fast():
    import time
    ctes = ["c0 AS (SELECT 1 AS x)"] + [
        f"c{k} AS (SELECT a.x FROM c{k - 1} a, c{k - 1} b)" for k in range(1, 22)]
    sql = "WITH " + ", ".join(ctes) + " SELECT o.id, c21.x FROM orders o, c21;"
    start = time.perf_counter()
    rules = _rules(sql, "postgres")
    assert time.perf_counter() - start < 1.0
    assert CROSS not in rules


def test_long_cte_chain_falls_back_to_the_finding():
    ctes = ["c0 AS (SELECT 1 AS x)"] + [
        f"c{k} AS (SELECT x FROM c{k - 1})" for k in range(1, 400)]
    sql = "WITH " + ", ".join(ctes) + " SELECT o.id, c399.x FROM orders o, c399;"
    assert CROSS in _rules(sql, "postgres")


def test_cte_chain_within_the_depth_bound_is_quiet():
    ctes = ["c0 AS (SELECT 1 AS x)"] + [
        f"c{k} AS (SELECT x FROM c{k - 1})" for k in range(1, 30)]
    sql = "WITH " + ", ".join(ctes) + " SELECT o.id, c29.x FROM orders o, c29;"
    assert CROSS not in _rules(sql, "postgres")


def test_recursion_error_in_the_one_row_test_keeps_the_finding(monkeypatch):
    from truequery.checks import sql as checks

    def boom(*args, **kwargs):
        raise RecursionError
    monkeypatch.setattr(checks, "_query_one_row", boom)
    sql = f"WITH {ONE_M} SELECT o.id, m.c FROM orders o, m;"
    assert CROSS in _rules(sql, "postgres")


# Fix round 3: only an additive aggregate of the one-row side's value alone
# adds up its copies. AVG, MIN, MAX, STDDEV of one repeated value are that
# value; SUM(o.amount * m.fx) counts each order once.
ONE_F = ("m AS (SELECT MAX(s.v) AS fx, MAX(s.name) AS name, COUNT(*) AS c "
         "FROM settings s)")
FOUR = ["postgres", "duckdb", "sqlite", "mysql"]


@pytest.mark.parametrize("sql", [
    f"WITH {ONE_F} SELECT SUM(m.c) FROM orders o, m",
    f"WITH {ONE_F} SELECT COUNT(m.c) FROM orders o, m",
    f"WITH {ONE_F} SELECT GROUP_CONCAT(m.name) FROM orders o, m",
    f"WITH {ONE_F} SELECT o.region, SUM(m.fx + 1) FROM orders o, m GROUP BY 1",
    f"WITH {ONE_F} SELECT SUM(m.c), AVG(m.c) FROM orders o, m",
])
@pytest.mark.parametrize("dialect", FOUR)
def test_additive_aggregate_of_the_one_row_side_fires(sql, dialect):
    assert CROSS in _rules(sql + ";", dialect), sql


@pytest.mark.parametrize("sql", [
    f"WITH {ONE_F} SELECT SUM(o.amount * m.fx) FROM orders o, m",
    f"WITH {ONE_F} SELECT AVG(m.c) FROM orders o, m",
    f"WITH {ONE_F} SELECT MAX(m.c) FROM orders o, m",
    f"WITH {ONE_F} SELECT MIN(m.c), COUNT(*) FROM orders o, m",
    f"WITH {ONE_F} SELECT STDDEV(m.c), VARIANCE(m.fx) FROM orders o, m",
    f"WITH {ONE_F} SELECT COUNT(DISTINCT m.c), SUM(DISTINCT m.c) "
    "FROM orders o, m",
    f"WITH {ONE_F} SELECT SUM(o.amount) * MAX(m.fx) FROM orders o, m",
    f"WITH {ONE_F} SELECT COUNT(CASE WHEN o.amount > m.fx THEN 1 END) "
    "FROM orders o, m",
])
@pytest.mark.parametrize("dialect", FOUR)
def test_exact_aggregate_of_the_one_row_side_is_quiet(sql, dialect):
    assert CROSS not in _rules(sql + ";", dialect), sql


@pytest.mark.parametrize("dialect,fires", [
    ("postgres", True), ("duckdb", True), ("snowflake", True),
    ("bigquery", True)])
def test_string_and_array_aggregates_of_the_one_row_side(dialect, fires):
    fn = {"postgres": "STRING_AGG(m.name, ',')", "duckdb": "ARRAY_AGG(m.name)",
          "snowflake": "LISTAGG(m.name, ',')",
          "bigquery": "ARRAY_AGG(m.name)"}[dialect]
    sql = f"WITH {ONE_F} SELECT {fn} FROM orders o, m;"
    assert (CROSS in _rules(sql, dialect)) is fires


def test_sqlite_total_of_the_one_row_side_fires():
    sql = f"WITH {ONE_F} SELECT TOTAL(m.c) FROM orders o, m;"
    assert CROSS in _rules(sql, "sqlite")


# Round 4, F5: a column the one-row side may or may not hold gets the
# general message, never "its value".
@pytest.mark.parametrize("dialect", FOUR)
def test_unplaceable_column_gets_the_general_message(dialect):
    sql = "SELECT SUM(amount) FROM orders, (SELECT * FROM settings LIMIT 1) s;"
    [f] = [f for f in check_text(sql, dialect=dialect)["findings"]
           if f["rule"] == CROSS]
    assert f["why"] == ("no predicate links s: every row pairs with every "
                        "row on the other side"), f["why"]


def test_explicit_cross_join_with_a_one_row_side_stays_quiet():
    sql = f"WITH {ONE_A} SELECT t.id, m.c FROM t CROSS JOIN m;"
    assert CROSS not in _rules(sql, "postgres")


def test_unparseable_cross_join_input_does_not_crash():
    findings = check_text("WITH m AS (SELECT COUNT(*) FROM a SELECT m.c "
                          "FROM m, i;", dialect="postgres")["findings"]
    assert CROSS not in [f["rule"] for f in findings]


@pytest.mark.parametrize("dialect", ["sqlite", "mysql"])
def test_two_argument_max_is_not_a_total(dialect):
    sql = "SELECT t.id, s.m FROM t, (SELECT MAX(u.a, u.b) AS m FROM u) s;"
    assert CROSS in _rules(sql, dialect)


@pytest.mark.parametrize("dialect,fires", [
    ("postgres", True), ("duckdb", True), (None, True), ("sqlite", False)])
def test_a_cte_defined_later_is_a_table_outside_sqlite(dialect, fires):
    # Inside a, `b` is the table b in Postgres and DuckDB; SQLite reads the
    # CTE b defined after it.
    sql = ("WITH a AS (SELECT t.id, b.c FROM t, b), "
           "b AS (SELECT COUNT(*) AS c FROM u) SELECT a.id FROM a;")
    assert (CROSS in _rules(sql, dialect)) is fires


@pytest.mark.parametrize("sql", [
    "SELECT t.id, s.x FROM t, (SELECT x FROM u LIMIT 1 BY x) s",
    "SELECT t.id, s.r FROM t, (SELECT json_populate_recordset(NULL::r, "
    "json_agg(u.x)) AS r FROM u) s",
])
def test_unknown_functions_and_limit_by_prove_nothing(sql):
    dialect = "clickhouse" if "BY x" in sql else "postgres"
    assert CROSS in _rules(sql + ";", dialect)
