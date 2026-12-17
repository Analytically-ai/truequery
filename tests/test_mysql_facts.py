"""`truequery init --from-db NAME --measure` on a real MySQL
(TRUEQUERY_TEST_MYSQL_DSN): the same shop as tests/test_facts_measure.py,
then what only MySQL has (collations, zero dates, ENUM lists, unsigned
numbers, several schemas)."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import threading
import time
from pathlib import Path

import facts_random as R
import facts_shop as S
import mysql_shop
import pytest

from truequery import facts as F, measure as M
from truequery.adapters.mysql import MySQLAdapter, parse_dsn

ENV = "TQ_FACTS_MYSQL_DSN"
PASSWORDS: list[str] = []


@pytest.fixture(scope="module")
def server():
    s = mysql_shop.Shop()
    PASSWORDS[:] = [s._pw["ro"]]
    made: list[str] = []

    def database(name: str, statements) -> str:
        name = f"tqfacts{name}{s.suffix}"
        made.append(name)
        s.run_admin([f"CREATE DATABASE {name}",
                     f"GRANT SELECT, SHOW VIEW ON {name}.* TO '{s.user['ro']}'@'%'"])
        # Zero dates need the strict modes off.
        s.run_admin(["SET SESSION sql_mode = 'ANSI_QUOTES'", *statements], name)
        return name
    s.database = database
    try:
        yield s
    finally:
        s.run_admin([f"DROP DATABASE IF EXISTS {n}" for n in reversed(made)])
        s.drop()


def load(shop, name: str) -> str:
    statements = [S.create(table, cols, '"') for table, (cols, _) in S.tables().items()]
    db = shop.database(name, statements + [
        "CREATE VIEW paid AS SELECT * FROM orders WHERE status = 'paid'"])
    con = shop._admin(db)
    try:
        with con.cursor() as cur:
            for table, (cols, rows) in S.tables().items():
                if rows:
                    cur.executemany(f"INSERT INTO {S.quote(table, '`')} VALUES "
                                    f"({', '.join(['%s'] * len(cols))})", rows)
    finally:
        con.close()
    return db


@pytest.fixture(scope="module")
def shop_db(server):
    return load(server, "shop")


def dsn(server, db: str) -> str:
    return server.dsn("ro").rsplit("/", 1)[0] + "/" + db


def build(server, db: str, adapter=MySQLAdapter, **kw) -> M.Result:
    ident = F._hash(["test", db])
    return M.build(F.Target("mysql", ident, ident, db),
                   lambda: adapter(parse_dsn(dsn(server, db)), connection_name="x"), **kw)


def columns(result, table):
    return result.doc["tables"][f"{result.doc['database']}.{table}"][
        "measured"]["columns"]


def links(result):
    return {(x["from"]["table"].split(".")[1], ",".join(x["from"]["columns"]),
             x["to"]["table"].split(".")[1], ",".join(x["to"]["columns"]))
            for x in result.doc["links"]}


def test_the_shop(server, shop_db):
    import test_facts_measure as T
    result = build(server, shop_db)
    T.check_shop(result.doc, shop_db)
    status = columns(result, "orders")["status"]
    # MySQL calls paid and PAID one value here
    assert status["distinct"] == 3
    assert status["values"][0] == "PAID" and len(status["values"]) == 3
    assert columns(result, "orders")["note"]["personal"].startswith("its values")
    assert columns(result, "orders")["order_date"]["max"] == "2025-12-28"
    again = build(server, shop_db, fresh=True)
    assert T.timeless(again.doc) == T.timeless(result.doc)
    assert build(server, shop_db).unchanged


def test_a_stopped_build_goes_on(server, shop_db):
    import test_facts_measure as T
    whole = build(server, shop_db, fresh=True)
    count = iter(range(60))

    class Stops(MySQLAdapter):
        def execute_readonly(self, sql, **kw):
            if next(count, None) is None:
                raise KeyboardInterrupt
            return super().execute_readonly(sql, **kw)
    with pytest.raises(KeyboardInterrupt):
        build(server, shop_db, Stops, fresh=True)
    rest = build(server, shop_db)
    assert rest.reused and T.timeless(rest.doc) == T.timeless(whole.doc)


def test_odd_mysql_columns(server):
    db = server.database("odd", [
        "CREATE TABLE odd (id BIGINT UNSIGNED, d DATE, dt DATETIME, kind "
        "ENUM('zz-secret-kind','zz-other'), flags SET('zz-flag-a','zz-flag-b'), "
        "t TIME, y YEAR, raw VARBINARY(20), j JSON, b BIT(3), f DOUBLE, ok BOOLEAN, "
        "pad CHAR(10), latin VARCHAR(20) CHARACTER SET latin1, blank TEXT, "
        "ctl VARCHAR(20), big DECIMAL(40,3), \"group\" INT)",
        "INSERT INTO odd WITH RECURSIVE r(n) AS (SELECT 0 UNION ALL SELECT n + 1 "
        "FROM r WHERE n < 39) SELECT 18446744073709551000 + n, "
        "IF(n % 2, '0000-00-00', '2024-03-01'), IF(n % 2, '0000-00-00 00:00:00', "
        "'2024-03-01 10:00:00'), 1 + n % 2, 1 + n % 3, '-12:30:00', 2000 + n % 3, "
        "X'00FF', '{\"a\": 1}', n % 8, n / 3, n % 2, 'x ', IF(n % 2, 'café', "
        "'cafe'), NULL, CONCAT('a', CHAR(27), CHAR(10), n % 2), "
        "1234567890123456789012345678901234567.125, n FROM r"])
    result = build(server, db)
    col = columns(result, "odd")
    assert not [c for c in col.values() if "not_measured" in c]
    assert col["id"]["distinct"] == 40
    assert {n for n, c in col.items() if "min" in c or "max" in c} == {"d", "dt"}
    assert col["id"]["values"][-1] == 18446744073709551039      # its list
    assert col["d"]["min"] == "0000-00-00" and col["d"]["max"] == "2024-03-01"
    assert len(col["d"]["values"]) == 2
    # in the list of values, not in the column's type
    assert col["kind"]["values"] == ["zz-other", "zz-secret-kind"]
    declared = result.doc["tables"][f"{db}.odd"]["declared"]["columns"]
    assert declared["kind"]["native"] == "enum" and declared["flags"]["native"] == "set"
    for name in ("raw", "j", "b"):
        assert col[name] == {"nulls": 0}
    assert col["latin"]["distinct"] == 1       # its collation ignores accents
    assert col["blank"]["nulls"] == 40
    assert col["big"]["values"] == ["1234567890123456789012345678901234567.125"]
    bare = build(server, db, values=False)
    assert "zz-" not in Path(bare.path).read_text(encoding="utf-8")


def test_the_collation_decides_what_matches(server):
    db = server.database("case", [
        "CREATE TABLE kits (kit_code VARCHAR(20), z INT)",
        "CREATE TABLE uses (kit_code VARCHAR(20))",
        "CREATE TABLE exact (kit_code VARCHAR(20) COLLATE utf8mb4_bin, n INT)",
        "INSERT INTO kits WITH RECURSIVE r(n) AS (SELECT 0 UNION ALL SELECT n + 1 "
        "FROM r WHERE n < 39) SELECT CONCAT('AB', 100 + n), 1 FROM r",
        "INSERT INTO uses SELECT LOWER(kit_code) FROM kits",
        "INSERT INTO uses SELECT kit_code FROM kits",
        "INSERT INTO exact SELECT LOWER(kit_code), 1 FROM kits",
        "INSERT INTO exact SELECT kit_code, 1 FROM kits"])
    result = build(server, db)
    assert columns(result, "uses")["kit_code"]["distinct"] == 40
    assert columns(result, "exact")["kit_code"]["distinct"] == 80
    assert ("uses", "kit_code", "kits", "kit_code") in links(result)
    assert result.doc["groups"] == []
    # a second table with each code once, in lower case: a link, and with the
    # same spelling a group
    server.run_admin(["CREATE TABLE bins (kit_code VARCHAR(30), n INT)",
                      "INSERT INTO bins SELECT LOWER(kit_code), 1 FROM kits",
                      "CREATE TABLE crates (kit_code VARCHAR(30), d DATE)",
                      "INSERT INTO crates SELECT kit_code, '2024-01-01' FROM kits"], db)
    result = build(server, db)
    [group] = result.doc["groups"]
    assert {m["table"].split(".")[1] for m in group["columns"]} == {"kits", "crates"}
    assert {"bins", "uses", "exact"} <= {t for a, _c, b, _d in links(result)
                                         for t in (a, b)}
    assert group["distinct"] == 40


def test_a_group_has_one_type_and_one_collation(server):
    """'01001' and '1001' both equal the number, not each other. 'ab' in a
    column that ignores case equals 'Ab' in another, and 'ab' in one that
    doesn't; those two don't equal each other."""
    many = ("WITH RECURSIVE r(n) AS (SELECT 1001 UNION ALL SELECT n + 1 FROM r "
            "WHERE n < 1060) SELECT {} FROM r")
    made = {"region": ("zip VARCHAR(9)", "CONCAT('0', n)"),
            "area": ("zip VARCHAR(9)", "CONCAT('0', n)"),
            "office": ("zip INT", "n"), "orders": ("zip VARCHAR(9)", "n"),
            "anycase": ("word VARCHAR(9)", "CONCAT('Ab', n)"),
            "again": ("word CHAR(9)", "CONCAT('Ab', n)"),
            "loose": ("word CHAR(9)", "CONCAT('ab', n)"),
            "lower": ("word VARCHAR(9) COLLATE utf8mb4_bin", "CONCAT('ab', n)")}
    db = server.database("kinds", [
        sql for t, (col, value) in made.items() for sql in (
            f"CREATE TABLE {t} ({col}, n_{t} DOUBLE)",
            f"INSERT INTO {t} " + many.format(f"{value}, 0.5"))])
    result = build(server, db)
    assert sorted(sorted(m["table"].split(".")[1] for m in g["columns"])
                  for g in result.doc["groups"]) == [["again", "anycase"], ["area", "region"]]
    direct = {frozenset((a, b)) for a, _c, b, _d in links(result)}
    for one, others in (("office", {"area", "region"}), ("office", {"orders"}),
                        ("lower", {"loose"}), ("loose", {"again", "anycase"})):
        assert any(one in pair and pair & others for pair in direct), (one, others)
    for link in result.doc["links"]:
        assert link["measured"]["share"] == 1


CODES = [f"{'Ab' if i else 'AB'}-{n:05d}" for i, n in enumerate(
    sorted(i * 7919 % 9973 for i in range(60)))]
UPPER = [c.upper() if i in (20, 41) else c for i, c in enumerate(CODES)]
SPACE = [c + " " if i in (20, 41) else c for i, c in enumerate(CODES)]


def coded(server, name: str, tables: dict) -> str:
    """One text column `code` a table: {table: (its collation, its codes)}."""
    return server.database(name, [sql for t, (rule, codes) in tables.items() for sql in (
        f"CREATE TABLE {t} (code VARCHAR(20){rule and ' COLLATE ' + rule}, v_{t} DOUBLE)",
        f"INSERT INTO {t} VALUES " + ", ".join(
            f"('{c}', {i / 7 + len(t)})" for i, c in enumerate(codes)))])


@pytest.mark.parametrize("name, rule, sides, alike", [
    ("alike", "", (CODES, CODES[::-1], CODES), True),
    ("upper", "", (CODES, UPPER), False),
    ("upper3", "", (CODES, CODES, UPPER), False),
    ("upper1", "", (UPPER, CODES, CODES), False),
    ("binary", "utf8mb4_bin", (CODES, CODES), True),
    ("pad", "utf8mb4_general_ci", (CODES, SPACE), False),       # PAD SPACE
    ("padbin", "utf8mb4_bin", (CODES, SPACE), False),           # so is this one
    ("nopad", "utf8mb4_0900_ai_ci", (CODES, CODES), True),
])
def test_a_group_says_whether_its_values_are_spelled_alike(server, name, rule, sides, alike):
    """The first and the last are, so one or two in the middle decide it."""
    db = coded(server, f"sp{name}", {f"t{n}": (rule, s) for n, s in enumerate(sides)})
    [group] = build(server, db).doc["groups"]
    assert len(group["columns"]) == len(sides) and group["distinct"] == 60
    assert group["same_spelling"] is alike


@pytest.mark.parametrize("name, rule, codes", [
    # NO PAD: a space after a text makes it another one
    ("npspace", "utf8mb4_0900_ai_ci", SPACE), ("bincase", "utf8mb4_bin", UPPER)])
def test_texts_the_collation_tells_apart_are_no_group(server, name, rule, codes):
    db = coded(server, name, {"one": (rule, CODES), "two": (rule, codes)})
    result = build(server, db)
    assert result.doc["groups"] == []
    for link in result.doc["links"]:
        assert link["measured"]["share"] < 1


def test_a_link_of_two_texts_names_the_collations(server):
    """Two columns of one collation compare with a third in one way."""
    many = [c for c in CODES[:50] for _ in range(3)]
    db = coded(server, "rules", {
        "kit": ("", CODES), "uses": ("", many), "exact": ("utf8mb4_bin", many),
        "pads": ("utf8mb4_general_ci", many)})
    with contextlib.closing(server._admin(db)) as con, con.cursor() as cur:
        cur.execute("SELECT COLLATION(code) FROM kit LIMIT 1")
        default = cur.fetchone()[0]
    result = build(server, db)
    got = {x["from"]["table"].split(".")[1]: x["text_rules"] for x in result.doc["links"]
           if x["to"]["table"] == f"{db}.kit" and "text_rules" in x}
    assert got["uses"] == {"from": default, "to": default}
    assert got["exact"] == {"from": "utf8mb4_bin", "to": default}
    # Two collations that ignore case: the server refuses to compare them.
    assert "pads" not in got


def test_declared_links_and_another_schema(server):
    db = server.database("fk", [
        "CREATE TABLE a (x INT, y INT, PRIMARY KEY (x, y))",
        "CREATE TABLE b (id INT PRIMARY KEY, x INT, y INT, up INT, "
        "FOREIGN KEY (x, y) REFERENCES a (x, y), FOREIGN KEY (up) REFERENCES b (id))",
        "INSERT INTO a VALUES (1, 1), (1, 2)",
        "INSERT INTO b VALUES (1, 1, 1, NULL), (2, 1, 1, 1), (3, 1, 2, 1)"])
    far = server.database("far", [
        f"CREATE TABLE c (id INT, b_id INT, FOREIGN KEY (b_id) REFERENCES {db}.b (id))",
        "INSERT INTO c VALUES (1, 1)"])
    result = build(server, db)
    assert links(result) == {("b", "x,y", "a", "x,y"), ("b", "up", "b", "id")}
    up = next(x for x in result.doc["links"] if x["from"]["columns"] == ["up"])
    assert up["source"] == "declared" and up["measured"]["share"] == 1
    assert up["rows_per_value"]["from"] == {"mean": 2, "max": 2, "repeated": 1}
    [missed] = build(server, far).doc["not_checked"]
    assert missed["reason"] == "other schema" and missed["columns"] == ["b_id"]


def test_a_dropped_table_and_a_slow_one(server, monkeypatch):
    db = server.database("drop", [
        "CREATE TABLE gone (id INT)", "CREATE TABLE stays (id INT)",
        "INSERT INTO gone VALUES (1)",
        "INSERT INTO stays WITH RECURSIVE r(n) AS (SELECT 0 UNION ALL SELECT "
        "n + 1 FROM r WHERE n < 39) SELECT n FROM r"])

    class Drops(MySQLAdapter):
        def catalog_details(self, **kw):
            out = super().catalog_details(**kw)
            server.run_admin(["DROP TABLE gone"], db)
            return out
    result = build(server, db, Drops)
    assert result.doc["tables"][f"{db}.gone"]["not_measured"] == {
        "reason": "query failed", "code": "1146"}
    assert result.doc["tables"][f"{db}.stays"]["measured"]["keys"] == [["id"]]

    class Slow(MySQLAdapter):
        def execute_readonly(self, sql, **kw):
            if "COUNT(DISTINCT" in sql:
                sql = ("SELECT COUNT(*) FROM stays a, stays b, stays c, stays d, "
                       "stays e, stays f WHERE a.id + b.id * c.id - d.id >= e.id * f.id")
                kw["timeout_ms"] = 300
            return super().execute_readonly(sql, **kw)
    slow = build(server, db, Slow, fresh=True)
    assert columns(slow, "stays")["id"]["not_measured"]["reason"] == "timed out"


def test_the_command(server, shop_db, tmp_path, monkeypatch, capsys, isolated_home):
    import test_facts_measure as T
    root = S.project(tmp_path / "proj", f"kind: mysql, dsn_env: {ENV}")
    monkeypatch.setenv(ENV, dsn(server, shop_db))
    monkeypatch.chdir(root)
    code, out, err = T.run(capsys, "init", "--from-db", "shop", "--measure",
                           "--schema", shop_db)
    assert code == 0 and "14 tables (1 empty), 1 view" in out, err
    printed = [(out, err), *T.every_command(capsys, root)]
    for stdout, stderr in printed:
        for secret in (*S.SECRETS, S.LONG[:40], *PASSWORDS):
            assert secret not in stdout + stderr
    assert T.files_holding(root, (*S.SECRETS, *PASSWORDS)) == set()
    assert T.files_holding(isolated_home, S.LISTED) == {"facts.json"}
    assert T.files_holding(isolated_home, (*S.PRIVATE, *PASSWORDS)) == set()
    code, out, _err = T.run(capsys, "init", "--from-db", "shop", "--measure",
                            "--no-values", "--json")
    assert code == 0 and json.loads(out)["facts"]["values_stored"] is False
    assert T.files_holding(isolated_home, (*S.SECRETS, S.LONG[:40])) == set()


def test_another_schema_has_its_own_facts(server, shop_db, tmp_path, monkeypatch,
                                          capsys):
    import test_facts_measure as T
    other = server.database("side", [
        "CREATE TABLE only_here (id INT)", "INSERT INTO only_here VALUES (1)"])
    root = S.project(tmp_path / "proj", f"kind: mysql, dsn_env: {ENV}")
    monkeypatch.setenv(ENV, dsn(server, shop_db))
    monkeypatch.chdir(root)
    assert T.run(capsys, "init", "--from-db", "shop", "--measure",
                 "--schema", other)[0] == 0
    assert T.run(capsys, "init", "--from-db", "shop", "--measure",
                 "--schema", shop_db)[0] == 0
    connections = {"shop": {"kind": "mysql", "dsn_env": ENV}}
    found = F.stores_for(F.resolve(str(root), "shop", connections))
    assert [s.meta()["database"] for s in found] == [shop_db, other]
    code, out, _err = T.run(capsys, "facts", "forget", "--connection", "shop")
    assert code == 0 and F.stores() == []
    code, _out, err = T.run(capsys, "init", "--from-db", "shop", "--measure",
                            "--schema", "no_such_schema")
    assert code == 2 and F.stores() == []
    assert os.listdir(root)


def test_the_output_says_which_database_was_measured(server, tmp_path, monkeypatch,
                                                     capsys):
    import test_facts_measure as T
    main = server.database("mainone", ["CREATE TABLE a (id INT)"])
    other = server.database("away", ["CREATE TABLE b (id INT)",
                                     "CREATE TABLE c (id INT)"])
    root = S.project(tmp_path / "proj", f"kind: mysql, dsn_env: {ENV}")
    monkeypatch.setenv(ENV, dsn(server, main))
    monkeypatch.chdir(root)
    code, out, err = T.run(capsys, "init", "--from-db", "shop", "--measure")
    assert code == 0 and f"{other}.b" in out          # drafts for all, as before
    assert f"measuring the tables of {main} only" in err
    assert f"Only {main} was measured (1 table)" in out
    assert f"measured shop, database {main}: 1 table" in out
    _code, out, err = T.run(capsys, "init", "--from-db", "shop", "--measure",
                            "--schema", main)
    assert "other databases" not in out + err


def test_computed_columns(server):
    db = server.database("computed", [
        "CREATE TABLE f (id INT, shade VARCHAR(20), norm VARCHAR(20) AS "
        "(LOWER(shade)) STORED, twice INT AS (id * 2) VIRTUAL, kind VARCHAR(9))",
        "INSERT INTO f (id, shade, kind) WITH RECURSIVE r(n) AS (SELECT 0 UNION ALL "
        "SELECT n + 1 FROM r WHERE n < 39) SELECT n, CONCAT('ZSH', n % 3), "
        "CONCAT('k', n % 2) FROM r"])
    col = columns(build(server, db), "f")
    assert col["norm"]["values"] == ["zsh0", "zsh1", "zsh2"] and \
        col["twice"]["values"][-1] == 78
    marked = build(server, db, private={"f": {"shade"}})
    assert "zsh" not in Path(marked.path).read_text(encoding="utf-8").lower()
    col = columns(marked, "f")
    assert col["norm"]["personal"] == col["twice"]["personal"] == F.COMPUTED
    assert col["kind"]["values"] == ["k0", "k1"] and len(col["id"]["values"]) == 40


@pytest.mark.parametrize("name,a_type,a_value,b_type,b_rows,want", [
    # 1 meets `1` and `001`: numbers and texts compare as numbers
    ("eqint", "INT", "i % 30 + 1", "VARCHAR(9)", [f"{z}{i}" for z in ("", "00")
                                         for i in range(1, 21)], (0.6667, 1, 2)),
    # the sale's collation ignores case, the join (with a binary one) doesn't
    ("eqbin", "VARCHAR(9)", "CONCAT(IF(i > 300, 'r', 'R'), i % 30 + 1)",
     "VARCHAR(9) COLLATE utf8mb4_bin", [f"r{i}" for i in range(1, 21)],
     (0.6667, 1, 1)),
    ("eqci", "VARCHAR(9)", "CONCAT(IF(i > 300, 'r', 'R'), i % 30 + 1)",
     "VARCHAR(9)", [f"r{i}" for i in range(1, 21)], (0.6667, 1, 1)),
])
def test_two_sides_that_dont_agree_on_equal(server, name, a_type, a_value, b_type,
                                            b_rows, want):
    db = server.database(name, [
        f"CREATE TABLE sale (w INT, region_code {a_type})",
        f"CREATE TABLE region (region_code {b_type}, n INT)",
        "INSERT INTO region VALUES " + ", ".join(f"('{v}', 0)" for v in b_rows),
        "INSERT INTO sale WITH RECURSIVE s (i) AS (SELECT 1 UNION ALL SELECT i + 1 "
        f"FROM s WHERE i < 600) SELECT i, {a_value} FROM s"])
    result = build(server, db)
    [link] = result.doc["links"]
    assert [link[e]["table"].split(".")[1] for e in ("from", "to")] == ["sale", "region"]
    con = server._admin(db)
    with con.cursor() as cur:
        cur.execute("SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM region r JOIN "
                    "sale s ON s.region_code = r.region_code GROUP BY s.w) g")
        most = int(cur.fetchone()[0])
        cur.execute("SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM region r JOIN sale "
                    "s ON s.region_code = r.region_code GROUP BY r.region_code) g")
        from_most = int(cur.fetchone()[0])
    con.close()
    assert (link["measured"]["share"], link["measured"]["share_back"],
            link["rows_per_value"]["to"]["max"]) == want and most == want[2]
    assert link["rows_per_value"]["from"]["max"] == from_most
    assert result.doc["not_checked"] == []


def test_large_whole_numbers_are_whole(server):
    db = server.database("big", [
        "CREATE TABLE tw (tweet_id BIGINT UNSIGNED)",
        "INSERT INTO tw WITH RECURSIVE s (i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM "
        "s WHERE i < 60) SELECT 18000000000000000001 + i * 7 FROM s"])
    tw = build(server, db).doc["tables"][f"{db}.tw"]["measured"]
    assert tw["columns"]["tweet_id"]["whole"] is True and tw["keys"] == [["tweet_id"]]


@pytest.mark.parametrize("seed", range(8))
def test_every_number_against_plain_sql(server, seed):
    """The same check as on SQLite, through another connection."""
    made = R.tables(seed, mixed=False)

    def q(name: str) -> str:
        return "`" + name.replace("`", "``") + "`"
    db = server.database(f"rnd{seed}", [
        f"CREATE TABLE {q(t)} (" + ", ".join(
            f"{q(c)} {kind.replace('31)', '31) COLLATE utf8mb4_bin')}"
            for c, kind in cols) + ")" for t, (cols, _rows) in made.items()])
    con = server._admin(db)
    try:
        with con.cursor() as cur:
            for t, (cols, rows) in made.items():
                if rows:
                    cur.executemany(f"INSERT INTO {q(t)} VALUES "
                                    f"({', '.join(['%s'] * len(cols))})", rows)

            def query(sql: str) -> list:
                cur.execute(sql)
                return list(cur.fetchall())

            def check() -> R.Check:
                one = R.Check(build(server, db).doc, query, q,
                              lambda x: f"CAST({x} AS BINARY)")
                one.everything()
                return one
            check()
            for sql in R.changes(seed, made, q):
                cur.execute(sql)
            con.commit()
            check = check()          # the second run: what changed, and no more
    finally:
        con.close()
    assert check.seen["rows"] > 1


def test_ctrl_c_during_a_query(ctrl_c, server, shop_db, monkeypatch):
    """The stop reaches the server too, and the next run goes on."""
    import test_facts_measure as T
    whole = build(server, shop_db, fresh=True)
    with monkeypatch.context() as patch:
        # A signal, not a flag: the process is waiting on the socket.
        T.slow(patch, lambda: signal.pthread_kill(
            threading.main_thread().ident, signal.SIGINT), 60, MySQLAdapter,
            "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE "
            "n < 900) SELECT COUNT(*) FROM r a JOIN r b JOIN r c JOIN r stopped "
            "WHERE a.n + b.n + c.n < stopped.n")
        with pytest.raises(KeyboardInterrupt):
            build(server, shop_db, fresh=True)
    con = server._admin()
    try:
        with con.cursor() as cur:
            for _ in range(50):
                cur.execute("SELECT COUNT(*) FROM information_schema.processlist "
                            "WHERE info LIKE '%%r stopped%%' AND id <> CONNECTION_ID()")
                left = cur.fetchone()[0]
                if not left:
                    break
                time.sleep(.1)
    finally:
        con.close()
    assert left == 0
    rest = build(server, shop_db)
    assert rest.reused and T.timeless(rest.doc) == T.timeless(whole.doc)
