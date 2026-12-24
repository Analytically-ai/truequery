"""result/join-fanout: COUNT of the one side when the WHERE picks one entity.

"How many people came to the picnic?" is often written as
COUNT(e.id) over events JOIN attendance, with the WHERE picking the one
event. The event's row repeats once per attendance row, and that repeat is
what's counted: COUNT(DISTINCT e.id) would answer 1. These tests keep that
shape quiet, through a bridge table with a filter on its far side too, and
keep the look-alikes that are wrong (a name that picks two rows, a ratio)
as findings. Generic shapes only.
"""

from __future__ import annotations

import sqlite3

import pytest

from resultcheck_shop import by_rule, verify_json

pytest.importorskip("duckdb")

DDL = [
    "CREATE TABLE events (id INTEGER PRIMARY KEY, name TEXT)",
    "CREATE TABLE members (id INTEGER PRIMARY KEY, size TEXT)",
    "CREATE TABLE attendance (id INTEGER PRIMARY KEY, event_id INTEGER, "
    "member_id INTEGER, status TEXT)",
    "CREATE TABLE genders (id INTEGER PRIMARY KEY, name TEXT)",
    "CREATE TABLE colours (id INTEGER PRIMARY KEY, name TEXT)",
    "CREATE TABLE people (id INTEGER PRIMARY KEY, gender_id INTEGER, "
    "colour_id INTEGER)",
    "INSERT INTO events VALUES (1, 'Picnic'), (2, 'Quiz'), (3, 'Walk')",
    "INSERT INTO members VALUES (1, 'M'), (2, 'M'), (3, 'L'), (4, 'S')",
    "INSERT INTO attendance VALUES (1, 1, 1, 'came'), (2, 1, 2, 'came'), "
    "(3, 1, 3, 'no-show'), (4, 2, 1, 'came'), (5, 2, 4, 'came'), "
    "(6, 3, 2, 'came')",
    "INSERT INTO genders VALUES (1, 'F'), (2, 'M')",
    "INSERT INTO colours VALUES (1, 'blue'), (2, 'green')",
    "INSERT INTO people VALUES (1, 1, 1), (2, 1, 2), (3, 1, NULL), "
    "(4, 1, 2), (5, 2, 1), (6, 2, 1)",
]
DATA_MD = """# club

```tq-config
version: 1
stack: plain
connections:
  duck: {kind: duckdb, path: data/club.duckdb}
  lite: {kind: sqlite, path: data/club.sqlite}
default_connection: lite
```
"""
EVENTS = ("FROM events e JOIN attendance a ON a.event_id = e.id "
          "JOIN members m ON a.member_id = m.id")


def club(root, *more):
    (root / "data").mkdir(parents=True)
    con = sqlite3.connect(root / "data" / "club.sqlite")
    for stmt in [*DDL, *more]:
        con.execute(stmt)
    con.commit()
    con.close()
    import duckdb
    dcon = duckdb.connect(str(root / "data" / "club.duckdb"))
    for stmt in [*DDL, *more]:
        dcon.execute(stmt)
    dcon.close()
    (root / "DATA.md").write_text(DATA_MD, encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    return club(tmp_path_factory.mktemp("club"))


@pytest.fixture(params=["duck", "lite"])
def conn(request):
    return request.param


def fanout(sql, monkeypatch, root, conn):
    code, doc, _ = verify_json(["--sql", sql, "--connection", conn],
                               monkeypatch, root)
    return code, by_rule(doc, "result/join-fanout")


@pytest.mark.parametrize("sql,table,counted", [
    # One event picked by name, the far side of the bridge filtered too:
    # the medium-size members at the picnic (2).
    (f"SELECT COUNT(e.id) AS n {EVENTS} WHERE e.name = 'Picnic' "
     "AND m.size = 'M'", "events", "attendance"),
    # The same, picked by its key, the join written the other way round.
    ("SELECT COUNT(e.id) AS n FROM events e JOIN attendance a "
     "ON e.id = a.event_id WHERE 1 = e.id", "events", "attendance"),
    # One member picked: the events they went to.
    ("SELECT COUNT(m.id) AS n FROM members m JOIN attendance a "
     "ON a.member_id = m.id WHERE m.id = 1 AND a.status = 'came'",
     "members", "attendance"),
])
def test_count_of_one_picked_entity_is_a_pass(monkeypatch, root, conn, sql,
                                              table, counted):
    code, (f,) = fanout(sql, monkeypatch, root, conn)
    assert f["status"] == "pass" and code == 0, f
    assert f"{table} rows repeat after the join" in f["why"]
    assert f"one per {counted} row" in f["why"]
    assert f"(the WHERE picks one {table} row)" in f["why"]
    assert f["fix"] == ""
    assert f["metrics"]["counts_joined_rows"] == "one row picked"


@pytest.mark.parametrize("sql", [
    # COUNT(*) of the joined rows for one event.
    "SELECT COUNT(*) AS n FROM events e JOIN attendance a "
    "ON a.event_id = e.id WHERE e.name = 'Picnic'",
    # A share of people of one gender with one colour, both lookups joined
    # by their key: every joined row is one person.
    "SELECT 100.0 * COUNT(CASE WHEN c.name = 'blue' THEN 1 END) / COUNT(*) "
    "AS pct FROM people p JOIN genders g ON g.id = p.gender_id "
    "LEFT JOIN colours c ON c.id = p.colour_id WHERE g.name = 'F'",
])
def test_counts_of_joined_rows_are_not_applicable(monkeypatch, root, conn, sql):
    """COUNT(*) and COUNT(CASE ...) read no table's column, so the fan-out
    check doesn't apply: it says so, rather than passing or failing. (The
    share query's exit code comes from a static rule, not from this check.)"""
    _, (f,) = fanout(sql, monkeypatch, root, conn)
    assert f["status"] == "not_applicable", f
    assert f["why"] == "no SUM, AVG or COUNT over a table's column", f


def test_name_that_picks_two_rows_keeps_the_finding(tmp_path, monkeypatch, conn):
    """Two events are called Picnic: not one entity, whatever the SQL says."""
    other = club(tmp_path, "INSERT INTO events VALUES (4, 'Picnic')",
                 "INSERT INTO attendance VALUES (7, 4, 4, 'came'), "
                 "(8, 4, 3, 'came')")
    code, (f,) = fanout(f"SELECT COUNT(e.id) AS n {EVENTS} "
                        "WHERE e.name = 'Picnic'", monkeypatch, other, conn)
    assert f["status"] == "fail" and code == 1, f
    assert "counts_joined_rows" not in f["metrics"]


@pytest.mark.parametrize("sql", [
    # A ratio for one picked event stays a finding: of the joined rows, or
    # of events? The SQL reads both ways.
    "SELECT 100.0 * SUM(CASE WHEN a.status = 'came' THEN 1 ELSE 0 END) "
    f"/ COUNT(e.id) AS pct {EVENTS} WHERE e.name = 'Picnic'",
    # No pin: every event's rows repeat.
    f"SELECT COUNT(e.id) AS n {EVENTS} WHERE m.size = 'M'",
    # The pin is inside an OR: not one entity.
    f"SELECT COUNT(e.id) AS n {EVENTS} WHERE e.name = 'Picnic' "
    "OR m.size = 'S'",
])
def test_look_alikes_stay_findings(monkeypatch, root, conn, sql):
    code, (f,) = fanout(sql, monkeypatch, root, conn)
    assert f["status"] == "fail" and code == 1, f
