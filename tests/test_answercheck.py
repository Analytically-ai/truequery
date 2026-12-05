"""0.3.1 answer checks on `verify --query`: the empty-result check on by
default (with --allow-empty and the tests-folder skip), a total over no
rows, the WHERE condition that removed everything, and the two new checks
`result/value-not-in-column` and `result/null-input-column`, on SQLite,
DuckDB and (when TRUEQUERY_TEST_PG_DSN is set) Postgres. Own fixture:
tests/answercheck_fixture.py."""

from __future__ import annotations

import json

import pytest

import answercheck_fixture as F
from resultcheck_shop import by_rule, run_cli
from truequery import resultcheck as RC

pytest.importorskip("duckdb")

NULL_SHAPE = ("SELECT country FROM tracks WHERE elevation IS NOT NULL "
              "ORDER BY elevation DESC LIMIT 1")
FEMALE = ("SELECT SUM(CASE WHEN gender = 'Female' THEN 1 ELSE 0 END) AS women "
          "FROM members")
EMAILS = [m[3] for m in F.rows()["members"]]


@pytest.fixture
def proj(tmp_path):
    return F.make(tmp_path / "p")


@pytest.fixture(params=["lite", "duck"])
def conn(request):
    return request.param


def q(root, monkeypatch, conn, sql, *extra):
    code, out, err = run_cli(["verify", "--connection", conn, "--sql", sql,
                              *extra, "--json"], monkeypatch, root)
    assert out.strip(), err
    return code, json.loads(out), err


def text(root, monkeypatch, conn, sql, *extra):
    return run_cli(["verify", "--connection", conn, "--sql", sql, *extra],
                   monkeypatch, root)


def statuses(doc, rule):
    return [f["status"] for f in by_rule(doc, rule)]


# -- Part 1 and 2: empty results ----------------------------------------------
def test_null_column_shape(proj, monkeypatch, conn):
    code, doc, _ = q(proj, monkeypatch, conn, NULL_SHAPE)
    assert code == 1
    (empty,) = by_rule(doc, RC.EMPTY)
    assert empty["status"] == "fail"
    assert ("WHERE `elevation IS NOT NULL` matches 0 of 12 rows in tracks"
            in empty["why"])
    (null,) = by_rule(doc, RC.NULL_INPUT)
    assert null["status"] == "fail"
    assert null["why"] == ("tracks.elevation is NULL in all 12 rows: WHERE "
                           "elevation IS NOT NULL drops every row")
    assert null["metrics"]["roles"] == ["drops_all", "drops_not_null",
                                        "filter_not_null", "sort"]


@pytest.mark.parametrize("sql,why", [
    # No filter: the sort is the effect.
    ("SELECT country FROM tracks ORDER BY elevation DESC LIMIT 1",
     "ORDER BY elevation picks an arbitrary row"),
    # Inside an OR the filter doesn't drop every row: say only what's true.
    ("SELECT country FROM tracks WHERE elevation IS NOT NULL OR country = "
     "'Chile' ORDER BY elevation LIMIT 1",
     "elevation IS NOT NULL is never true; ORDER BY elevation picks an "
     "arbitrary row"),
    # Any top-level comparison on it drops every row.
    ("SELECT country, AVG(elevation) FROM tracks WHERE elevation > 100 "
     "GROUP BY 1", "a WHERE condition on elevation drops every row"),
    ("SELECT country FROM tracks WHERE NOT (elevation IS NULL)",
     "WHERE elevation IS NOT NULL drops every row"),
    # The condition that drops the rows is the comparison, not the OR.
    ("SELECT country FROM tracks WHERE elevation > 5 AND (elevation IS NOT "
     "NULL OR country = 'x')", "a WHERE condition on elevation drops every row"),
    # Not IS NULL tests: they keep every row, so no "drops" claim.
    ("SELECT country FROM tracks WHERE elevation IS NOT TRUE",
     "a filter on elevation sees only NULLs"),
    ("SELECT country FROM tracks WHERE elevation IS NOT FALSE",
     "a filter on elevation sees only NULLs"),
    ("SELECT country FROM tracks WHERE COALESCE(elevation, 0) > -1",
     "a filter on elevation sees only NULLs"),
    ("SELECT country FROM tracks WHERE elevation IS NULL ORDER BY elevation",
     "ORDER BY elevation picks an arbitrary row; elevation IS NULL is true "
     "for every row"),
    # A filter in a subquery: the outer query's effects still apply.
    ("SELECT AVG(elevation) AS a FROM tracks WHERE track_id IN (SELECT "
     "track_id FROM tracks WHERE elevation IS NOT NULL)",
     "elevation IS NOT NULL is never true; aggregates over elevation are "
     "NULL (COUNT(elevation) is 0)"),
])
def test_null_input_wording(proj, monkeypatch, conn, sql, why):
    _, doc, _ = q(proj, monkeypatch, conn, sql)
    (null,) = [f for f in by_rule(doc, RC.NULL_INPUT) if f["status"] == "fail"]
    assert null["why"] == "tracks.elevation is NULL in all 12 rows: " + why


def test_legit_empty_and_allow_empty(proj, monkeypatch, conn):
    sql = "SELECT member_id FROM members WHERE member_id > 1000"
    code, doc, _ = q(proj, monkeypatch, conn, sql)
    (f,) = by_rule(doc, RC.EMPTY)
    assert code == 1 and f["status"] == "fail"
    assert "say so to the user" in f["fix"]
    assert "`member_id > 1000` matches 0 of 40 rows in members" in f["why"]
    code, doc, _ = q(proj, monkeypatch, conn, sql, "--allow-empty")
    assert code == 0 and statuses(doc, RC.EMPTY) == ["not_applicable"]
    code, _, err = run_cli(["verify", "--sql", sql, "--allow-empty",
                            "--expect-rows"], monkeypatch, proj)
    assert code == 2 and "not both" in err


def test_tests_folder_skips_unless_expect_rows(proj, monkeypatch, conn):
    for folder in ("tests", "test"):
        (proj / folder).mkdir()
        (proj / folder / "no_bad_gender.sql").write_text(
            "SELECT member_id FROM members WHERE gender NOT IN ('F', 'M')\n",
            encoding="utf-8")
        rel = f"{folder}/no_bad_gender.sql"
        code, out, _ = run_cli(["verify", "--connection", conn, "--query", rel,
                                "--json"], monkeypatch, proj)
        (f,) = by_rule(json.loads(out), RC.EMPTY)
        assert code == 0 and f["status"] == "not_applicable"
        assert "tests folder" in f["why"]
        code, out, _ = run_cli(["verify", "--connection", conn, "--query", rel,
                                "--expect-rows", "--json"], monkeypatch, proj)
        assert by_rule(json.loads(out), RC.EMPTY)[0]["status"] == "fail"
    assert not RC.is_assertion_path("models/tests_report.sql")
    assert RC.is_assertion_path("dbt\\tests\\a.sql")


def test_total_over_no_rows(proj, monkeypatch, conn):
    for sql in ("SELECT COUNT(*) AS n FROM members WHERE city = 'Paris'",
                "SELECT SUM(amount) AS s, MAX(amount) AS m FROM visits "
                "WHERE kind = 'sprint'"):
        code, doc, _ = q(proj, monkeypatch, conn, sql)
        (f,) = by_rule(doc, RC.EMPTY)
        assert code == 1 and f["status"] == "fail", sql
        assert f["why"].startswith("the total covers no rows, though")
        assert "zero is the right answer, say so to the user" in f["fix"]
    # A NULL total over rows is not empty (all-null-column has it).
    code, doc, _ = q(proj, monkeypatch, conn, "SELECT MAX(elevation) FROM tracks")
    (f,) = by_rule(doc, RC.EMPTY)
    assert f["status"] == "pass" and f["metrics"]["covered_rows"] == 12
    assert statuses(doc, RC.NULL_INPUT) == ["fail"]
    code, doc, _ = q(proj, monkeypatch, conn, "SELECT COUNT(*) FROM visits")
    assert statuses(doc, RC.EMPTY) == ["pass"]


def test_no_single_table_condition(proj, monkeypatch, conn):
    code, doc, _ = q(proj, monkeypatch, conn,
                     "SELECT v.visit_id FROM visits v JOIN members m ON "
                     "m.member_id = v.member_id WHERE v.kind = 'race' AND "
                     "m.city = 'Lima' AND v.amount > 1000")
    (f,) = by_rule(doc, RC.EMPTY)
    assert "WHERE `v.amount > 1000` matches 0 of 100 rows in visits" in f["why"]
    code, doc, _ = q(proj, monkeypatch, conn,
                     "SELECT v.visit_id FROM visits v JOIN members m ON "
                     "m.member_id = v.member_id WHERE v.kind = 'race' AND "
                     "v.kind = 'practice'")
    (f,) = by_rule(doc, RC.EMPTY)
    assert ("each of the 2 WHERE conditions checked matches rows on its own "
            "table") in f["why"]


# -- Part 3: value-not-in-column ------------------------------------------------
def test_female_finding_values_on_stdout_only(proj, monkeypatch, conn):
    code, doc, _ = q(proj, monkeypatch, conn, FEMALE)
    (f,) = [x for x in by_rule(doc, RC.VALUE) if x["status"] == "fail"]
    assert code == 1 and f["why"] == "no row in members has gender = 'Female'"
    assert "display" not in f and "value_hints" not in doc
    assert "'F'" not in json.dumps(doc)
    evidence = (proj / ".truequery" / "evidence.jsonl").read_text("utf-8")
    session = (proj / ".truequery" / "session.json").read_text("utf-8")
    for blob in (evidence, session):
        assert "'F'" not in blob and "Female" not in blob
    _, out, _ = run_cli(["verify", "--connection", conn, "--sql", FEMALE,
                         "--json", "--rows"], monkeypatch, proj)
    assert json.loads(out)["value_hints"] == [
        "values in members.gender: 'F' 20 · 'M' 20"]
    _, out, _ = text(proj, monkeypatch, conn, FEMALE)
    assert "  values in members.gender: 'F' 20 · 'M' 20" in out
    receipt = out[out.index("TrueQuery receipt"):]
    assert "'F' 20" not in receipt


def test_case_only(proj, monkeypatch, conn):
    sql = "SELECT member_id FROM members WHERE status = 'active'"
    code, doc, _ = q(proj, monkeypatch, conn, sql)
    (f,) = [x for x in by_rule(doc, RC.VALUE) if x["status"] == "fail"]
    assert f["metrics"]["case_only"] is True
    assert "differs only in case" in f["why"] and "Active" not in f["why"]
    _, out, _ = text(proj, monkeypatch, conn, sql)
    assert ("'Active' exists in members.status; the comparison is "
            "case-sensitive") in out


def test_pii_column_shows_no_values(proj, monkeypatch, conn):
    sql = "SELECT member_id FROM members WHERE email = 'Person1@example.org'"
    code, doc, _ = q(proj, monkeypatch, conn, sql, "--rows")
    (f,) = [x for x in by_rule(doc, RC.VALUE) if x["status"] == "fail"]
    assert f["metrics"]["pii"] is True and "Person1" not in f["why"]
    assert "Person1" not in json.dumps(doc)
    _, out, _ = text(proj, monkeypatch, conn, sql)
    for value in EMAILS:
        assert value not in out
    assert "not shown (a contract marks it pii)" in out


def test_literal_in_case_on_filter_and_cte(proj, monkeypatch, conn):
    sqls = {
        "on": "SELECT COUNT(*) FROM visits v JOIN members m ON m.member_id = "
              "v.member_id AND m.gender = 'Female'",
        "case": FEMALE,
        "cte": "WITH w AS (SELECT * FROM members WHERE city = 'Paris') "
               "SELECT COUNT(*) FROM w",
        "subquery": "SELECT member_id FROM members WHERE member_id IN "
                    "(SELECT member_id FROM visits WHERE kind = 'sprint')",
        "union": "SELECT name FROM tracks WHERE country = 'Norway' UNION "
                 "SELECT city FROM members WHERE city = 'Rome'",
        "view": "SELECT status FROM member_view WHERE gender = 'Female'",
        "like": 'SELECT * FROM members m WHERE m."city" LIKE \'Ber%\'',
    }
    if conn == "duck":
        sqls["filter"] = ("SELECT COUNT(*) FILTER (WHERE gender = 'Female') "
                          "FROM members")
    for name, sql in sqls.items():
        _, doc, _ = q(proj, monkeypatch, conn, sql)
        assert "fail" in statuses(doc, RC.VALUE), name


def test_quiet_cases(proj, monkeypatch, conn):
    quiet = [
        "SELECT member_id FROM members WHERE gender = 'F'",
        "SELECT member_id FROM members WHERE gender IN ('F', 'M')",
        "SELECT member_id FROM members WHERE city LIKE 'Os%'",
        # a string literal that names a column is still a value
        "SELECT member_id FROM members WHERE 'status' = 'status'",
        # a missing value under NOT is harmless
        "SELECT member_id FROM members WHERE gender NOT IN ('X', 'F') "
        "AND city NOT LIKE 'Ber%' AND NOT (status = 'Gone')",
        # a CTE's column isn't a base-table column
        "WITH w AS (SELECT member_id, 'x' AS tag FROM members) "
        "SELECT member_id FROM w WHERE tag = 'x'",
    ]
    for sql in quiet:
        _, doc, _ = q(proj, monkeypatch, conn, sql)
        assert "fail" not in statuses(doc, RC.VALUE), sql
        assert "fail" not in statuses(doc, RC.NULL_INPUT), sql
    # a parameter makes the query unrunnable: nothing new runs
    code, _, err = run_cli(["verify", "--connection", conn, "--sql",
                            "SELECT * FROM members WHERE gender = ?"],
                           monkeypatch, proj)
    assert code in (2, 3)


def test_literal_cap(proj, monkeypatch, conn):
    values = ", ".join(f"'v{i}'" for i in range(20))
    _, doc, _ = q(proj, monkeypatch, conn,
                  f"SELECT member_id FROM members WHERE city IN ({values})")
    found = by_rule(doc, RC.VALUE)
    assert [f["status"] for f in found].count("fail") == 8
    (nv,) = [f for f in found if f["status"] == "not_verified"]
    assert nv["why"] == ("12 of 20 string comparisons not checked: at most 8 "
                         "are checked per query")


def test_time_cap(proj, monkeypatch, conn):
    monkeypatch.setattr(RC.Runner, "left_ms", lambda self: 0)
    code, doc, _ = q(proj, monkeypatch, conn, NULL_SHAPE + "")
    assert statuses(doc, RC.EMPTY) == ["not_verified"]
    (nv,) = by_rule(doc, RC.NULL_INPUT)
    assert nv["status"] == "not_verified" and "time cap was used up" in nv["why"]
    _, doc, _ = q(proj, monkeypatch, conn, FEMALE)
    (nv,) = by_rule(doc, RC.VALUE)
    assert nv["status"] == "not_verified" and "time cap" in nv["why"]


def test_new_rules_overridable_and_in_loop(proj, monkeypatch, conn):
    code, doc, _ = q(proj, monkeypatch, conn, FEMALE, "--allow-result",
                     RC.VALUE, "--allow-result", RC.ALL_NULL)
    assert RC.VALUE in doc["overridden"]
    session = json.loads((proj / ".truequery" / "session.json")
                         .read_text("utf-8"))
    entry = session["result_checks"]["ad-hoc"]
    assert RC.VALUE not in entry["open_findings"]
    q(proj, monkeypatch, conn, NULL_SHAPE, "--target", "t2")
    session = json.loads((proj / ".truequery" / "session.json")
                         .read_text("utf-8"))
    assert RC.NULL_INPUT in session["result_checks"]["t2"]["open_findings"]


# -- Postgres, where it differs --------------------------------------------------
PG_TABLES = [
    "CREATE TABLE shop.tracks (track_id integer PRIMARY KEY, name text, "
    "country text, elevation integer);",
    "CREATE TABLE shop.members (member_id integer PRIMARY KEY, gender text, "
    "status text, email text, city text);",
]


@pytest.fixture(scope="module")
def pg():
    import pg_shop
    s = pg_shop.Shop()
    data = F.rows()
    stmts = list(PG_TABLES)
    for table in ("tracks", "members"):
        for row in data[table]:
            vals = ", ".join("NULL" if v is None else
                             (f"'{v}'" if isinstance(v, str) else str(v))
                             for v in row)
            stmts.append(f"INSERT INTO shop.{table} VALUES ({vals});")
    stmts += [f"GRANT SELECT ON ALL TABLES IN SCHEMA shop TO {r};"
              for r in s.role.values()]
    stmts += [f'ALTER ROLE {r} IN DATABASE "{s.db}" SET search_path = shop'
              for r in s.role.values()]
    s.run_admin(stmts)
    yield s
    s.drop()


def test_postgres(pg, tmp_path, monkeypatch):
    monkeypatch.setenv("TQ_AC_DSN", pg.dsn("ro"))
    root = tmp_path / "pgp"
    (root / "contracts").mkdir(parents=True)
    (root / "contracts" / "members.yml").write_text(F.CONTRACT, "utf-8")
    (root / "DATA.md").write_text(
        "# DATA.md\n\n```tq-config\nversion: 1\nstack: plain\nconnections:\n"
        "  pg: {kind: postgres, dsn_env: TQ_AC_DSN}\n"
        "default_connection: pg\n```\n", encoding="utf-8")
    code, doc, _ = q(root, monkeypatch, "pg", NULL_SHAPE)
    assert statuses(doc, RC.EMPTY) == ["fail"] and statuses(
        doc, RC.NULL_INPUT) == ["fail"]
    # LIKE is case-sensitive on Postgres: a case-only finding
    code, doc, _ = q(root, monkeypatch, "pg",
                     "SELECT member_id FROM members WHERE status LIKE 'act%'")
    (f,) = [x for x in by_rule(doc, RC.VALUE) if x["status"] == "fail"]
    assert f["metrics"]["case_only"] is True
    _, out, _ = text(root, monkeypatch, "pg", FEMALE)
    assert "values in members.gender: 'F' 20 · 'M' 20" in out
    _, out, _ = text(root, monkeypatch, "pg",
                     "SELECT member_id FROM members WHERE email = 'x@y.z'")
    assert not any(v in out for v in EMAILS) and "pii" in out


# -- IN lists: a value no row holds, beside one that matches -----------------
@pytest.mark.parametrize("sql,flagged", [
    # A defensive list: 'Female' isn't there, 'F' is: not a wrong filter.
    ("SELECT COUNT(*) FROM members WHERE gender IN ('F', 'Female')", []),
    # Inside a profiling expression too.
    ("SELECT SUM(gender IN ('M', 'Male', '')) AS n FROM members", []),
    # Nothing in the list matches: each value is still named.
    ("SELECT COUNT(*) FROM members WHERE gender IN ('Female', 'Woman')",
     ["Female", "Woman"]),
    # The same value also compared on its own: still a wrong filter there.
    ("SELECT COUNT(*) FROM members WHERE gender IN ('F', 'Female') "
     "OR gender = 'Female'", ["Female"]),
    # A one-value list is a plain comparison.
    ("SELECT COUNT(*) FROM members WHERE gender IN ('Female')", ["Female"]),
    # Two lists: in the second, nothing else matches.
    ("SELECT COUNT(*) FROM members WHERE gender IN ('F', 'Woman') "
     "AND gender IN ('Woman', 'Lady')", ["Woman", "Lady"]),
])
def test_in_list_alternatives(proj, monkeypatch, conn, sql, flagged):
    _, doc, _ = q(proj, monkeypatch, conn, sql, "--allow-empty")
    fails = [f["why"] for f in by_rule(doc, "result/value-not-in-column")
             if f["status"] == "fail"]
    assert sorted(fails) == sorted(f"no row in members has gender = '{v}'"
                                   for v in flagged)


def test_in_list_case_variant_still_flagged(proj, monkeypatch, conn):
    """The data holds 'f'-cased values the list doesn't name: the other
    value matching doesn't hide that 'f' rows are left out."""
    _, doc, _ = q(proj, monkeypatch, conn,
                  "SELECT COUNT(*) FROM members WHERE gender IN ('m', 'M', 'f')",
                  "--allow-empty")
    fails = [f for f in by_rule(doc, "result/value-not-in-column")
             if f["status"] == "fail"]
    # 'm' sits beside 'M' (a defensive list); 'f' has no 'F' beside it.
    assert [f["metrics"]["case_only"] for f in fails] == [True]
    assert fails[0]["why"].split(";")[0] == "no row in members has gender = 'f'"


def test_in_list_pass_line_says_so(proj, monkeypatch, conn):
    _, doc, _ = q(proj, monkeypatch, conn,
                  "SELECT COUNT(*) FROM members WHERE gender IN ('F', 'Female')")
    passed = [f for f in by_rule(doc, "result/value-not-in-column")
              if f["status"] == "pass"]
    assert passed[0]["why"] == (
        "every string literal found in its column, or listed in an IN list "
        "beside one that was (2 checked)")
    code, out, _ = text(proj, monkeypatch, conn,
                        "SELECT COUNT(*) FROM members WHERE gender IN ('F', 'Female')")
    assert ("note: members.gender: 'Female' isn't in any row; another value "
            "in its IN list is") in out


def test_in_list_value_kept_when_the_answer_is_empty(proj, monkeypatch, conn):
    """No rows (or a total over none): the missing listed value may be the
    cause, so it is still flagged."""
    _, doc, _ = q(proj, monkeypatch, conn,
                  "SELECT COUNT(*) FROM members WHERE gender IN ('F', 'Female') "
                  "AND member_id < 0")
    fails = [f["why"] for f in by_rule(doc, "result/value-not-in-column")
             if f["status"] == "fail"]
    assert fails == ["no row in members has gender = 'Female'"]
