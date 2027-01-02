#!/usr/bin/env python3
"""Verify every planted/clean pair.

For each pair:
  * load the schema into a fresh in-memory database (sqlite3 or duckdb),
  * run planted and clean,
  * assert both run, that their results differ,
  * assert the clean result equals the answer derived by hand from RULES.md
    (EXPECTED below; derivations are in VERIFY.md).

Usage: python3 -I verify.py [path/to/out]
"""
import datetime
import decimal
import os
import sqlite3
import sys

import duckdb

OUT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__)))

SCHEMAS = {
    "sqlite": "schemas/cloudnote_billing.sql",
    "duckdb": "schemas/helphub_support.sql",
}

D = datetime.date
EXPECTED = {
    # ---------------- SQLite / CloudNote billing ----------------
    "blind3_sqlite_01": [("enterprise", 750.0), ("starter", 357.0), ("team", 570.0)],
    "blind3_sqlite_02": [("DE", 1920.0), ("GB", 540.0), ("NO", 576.0), ("US", 17088.0)],
    "blind3_sqlite_03": [("2024-04", 728.83), ("2024-05", 5453.32), ("2024-06", 1695.98)],
    "blind3_sqlite_04": [("2024-04", 1), ("2024-05", 3), ("2024-06", 2)],
    "blind3_sqlite_05": [(102, "Birch & Co", "starter_y"), (104, "Cobalt Labs", "team_y"),
                         (107, "Evergreen Health", "ent_y"), (113, "Juniper Schools", "starter_y")],
    "blind3_sqlite_06": [(4,)],
    "blind3_sqlite_07": [("ach", 1, 100.0), ("card", 19, 57.89), ("sepa", 6, 100.0), ("wire", 1, 100.0)],
    "blind3_sqlite_08": [(1, "Acme Analytics", 2), (2, "Birch & Co", 1), (3, "Cobalt Labs", 1),
                         (4, "Dune Media", 0), (6, "Evergreen Health", 2), (7, "Fjord AS", 1),
                         (9, "Granite Legal", 1), (12, "Juniper Schools", 3), (14, "Lumen Partners", 0)],
    "blind3_sqlite_09": [(9, 6.11)],
    "blind3_sqlite_10": [("enterprise", 1), ("starter", 4), ("team", 3)],
    # ---------------- DuckDB / HelpHub support ----------------
    "blind3_duckdb_01": [(D(2024, 6, 3), 3), (D(2024, 6, 4), 2), (D(2024, 6, 5), 2), (D(2024, 6, 6), 3),
                         (D(2024, 6, 7), 1), (D(2024, 6, 8), 1), (D(2024, 6, 9), 2)],
    "blind3_duckdb_02": [("high", 5, 47.0), ("low", 3, 310.0), ("normal", 8, 82.75), ("urgent", 3, 30.0)],
    "blind3_duckdb_03": [(11, 8, 72.73)],
    "blind3_duckdb_04": [("high", 5, 14.87), ("low", 2, 6.75), ("normal", 5, 8.65), ("urgent", 3, 3.17)],
    "blind3_duckdb_05": [(1, "Ana Ortiz", "Tier1", 1), (2, "Sam Lee", "Tier1", 1),
                         (3, "Sam Lee", "Tier2", 2), (4, "Priya Nair", "Tier2", 4)],
    "blind3_duckdb_06": [("Tier1", 11, 81.82), ("Tier2", 8, 75.0)],
    "blind3_duckdb_07": [("closed", 1), ("open", 1), ("pending", 2), ("solved", 14)],
    "blind3_duckdb_08": [("Northwind Bank", 5, 1), ("Orbit Games", 4, 2),
                         ("Pinecone Dental", 3, 3), ("Tidewater Insurance", 3, 3)],
    "blind3_duckdb_09": [(1, "Ana Ortiz", 5), (2, "Sam Lee", 6), (3, "Sam Lee", 5),
                         (4, "Priya Nair", 4), (7, "Mei Chen", 0)],
    "blind3_duckdb_10": [("Tier1", 220), ("Tier2", 325)],
}


def norm(v):
    if isinstance(v, decimal.Decimal):
        v = float(v)
    if isinstance(v, float):
        return round(v, 2)
    if isinstance(v, datetime.datetime):
        return v.isoformat(" ")
    if isinstance(v, datetime.date):
        return v.isoformat()
    return v


def norm_rows(rows):
    return [tuple(norm(v) for v in r) for r in rows]


def read(rel):
    with open(os.path.join(OUT, rel), encoding="utf-8") as f:
        return f.read()


def run(db, schema_sql, query_sql):
    if db == "sqlite":
        con = sqlite3.connect(":memory:")
        con.executescript(schema_sql)
        rows = con.execute(query_sql).fetchall()
        con.close()
    else:
        con = duckdb.connect(":memory:")
        con.execute(schema_sql)
        rows = con.execute(query_sql).fetchall()
        con.close()
    return rows


def main():
    failures = 0
    for pair_id in sorted(EXPECTED):
        db = pair_id.split("_")[1]
        schema_sql = read(SCHEMAS[db])
        planted = run(db, schema_sql, read(f"cases/{db}/{pair_id}_planted.sql"))
        clean = run(db, schema_sql, read(f"cases/{db}/{pair_id}_clean.sql"))
        p, c, e = norm_rows(planted), norm_rows(clean), norm_rows(EXPECTED[pair_id])
        differ = p != c
        correct = c == e
        status = "OK" if (differ and correct) else "FAIL"
        if status == "FAIL":
            failures += 1
        print(f"== {pair_id} [{status}] differ={differ} clean_matches_expected={correct}")
        print(f"   planted ({len(p)} rows): {p}")
        print(f"   clean   ({len(c)} rows): {c}")
        if not correct:
            print(f"   expected         : {e}")
    print(f"\n{len(EXPECTED)} pairs checked, {failures} failure(s)")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
