"""Planted SQLite databases for `truequery facts map`: near-copies, cut-down
copies, copies with renamed columns, tables about the same thing that aren't
copies, lists of codes and event logs of one shape, and tables that look
like nothing else. Every row is made by a formula, so two builds see the
same data. `PAIRS` are the look-alike pairs a reader would want side by
side; `APART` are pairs that hold different things."""

from __future__ import annotations

import sqlite3
from pathlib import Path


def day(n: int, year: int = 2024) -> str:
    return f"{year}-{1 + n % 12:02d}-{1 + n % 28:02d}"


def _sales(n: int, first: int = 1) -> list[tuple]:
    return [(i, 1 + i * 7 % 300, 1 + i * 11 % 80, 1 + i % 12, round(3 + i * 13 % 900 / 10, 2),
             1 + i % 5, day(i)) for i in range(first, first + n)]


SALES = ("sale_id INTEGER, customer_id INTEGER, product_id INTEGER, store_id INTEGER, "
         "amount REAL, quantity INTEGER, sold_on DATE")
SHIP = ("shipment_id", "sale_id", "carrier_id", "depot_id", "parcels", "weight_g",
        "shipped_day", "arrived_day", "insured", "fragile", "signed", "attempts", "zone")
CUSTOMER = ("customer_id INTEGER, first_name TEXT, last_name TEXT, city TEXT, "
            "segment TEXT, joined_on DATE")


def warehouse(codes: int = 8, logs: int = 6, extra: int = 0) -> dict:
    """{table: (columns, rows)}. `extra` tables with nothing in common."""
    sales = _sales(2000)
    customers = [(i, f"F{i % 97}", f"L{i % 89}", f"City {i % 23}", ("retail", "pro", "gov")[i % 3],
                  day(i, 2020)) for i in range(1, 301)]
    out = {
        # a fact table, its staging twin, last year's cut, a copy with renamed columns
        "sales": (SALES, sales),
        "sales_staging": (SALES, sales[:1900]),
        "sales_2023": ("sale_id INTEGER, customer_id INTEGER, product_id INTEGER, "
                       "store_id INTEGER, amount REAL, quantity INTEGER, sold_on DATE, "
                       "batch_no INTEGER",
                       [(*r[:6], day(r[0], 2023), 7) for r in _sales(800, 3001)]),
        "sales_backup": ("sale_no INTEGER, customer_ref INTEGER, product_ref INTEGER, "
                         "store_ref INTEGER, sale_amount REAL, units INTEGER, sale_date DATE",
                         sales[:1500]),
        # one thing, two tables that aren't copies; and what belongs to it
        "customers": (CUSTOMER, customers),
        "customer_master": ("customer_id INTEGER, email_domain TEXT, credit_band TEXT, "
                            "region TEXT, active INTEGER",
                            [(i, f"d{i % 7}.test", "ABCD"[i % 4], f"R{i % 6}", i % 2)
                             for i in range(1, 301)]),
        "customer_addresses": ("address_id INTEGER, customer_id INTEGER, street TEXT, "
                               "postcode TEXT, kind TEXT",
                               [(i, 1 + i % 300, f"{i} Main St", f"P{i % 400:04d}",
                                 ("home", "work")[i % 2]) for i in range(1, 601)]),
        "products": ("product_id INTEGER, sku TEXT, title TEXT, price REAL, category TEXT",
                     [(i, f"SKU{i:05d}", f"Thing {i}", round(i * 1.7, 2), f"cat{i % 9}")
                      for i in range(1, 81)]),
        "product_catalog": ("item_id INTEGER, item_sku TEXT, item_title TEXT, "
                            "list_price REAL, item_category TEXT",
                            [(i, f"SKU{i:05d}", f"Thing {i}", round(i * 1.7, 2), f"cat{i % 9}")
                             for i in range(1, 81)]),
        "stores": ("store_id INTEGER, store_name TEXT, opened_on DATE",
                   [(i, f"Store {i}", day(i, 2010)) for i in range(1, 13)]),
        # a cut-down copy: most of its columns are in a wider table
        "shipments": (", ".join(f"{c} INTEGER" for c in SHIP), [
            tuple(i * (k + 1) for k in range(len(SHIP))) for i in range(1, 301)]),
        "shipments_lite": (", ".join(f"{c} INTEGER" for c in SHIP[:8]), [
            tuple(i * (k + 1) for k in range(8)) for i in range(1, 121)]),
        "returns": ("return_id INTEGER, sale_id INTEGER, reason TEXT, returned_on DATE",
                    [(i, 1 + i * 17 % 2000, ("size", "late", "broken")[i % 3], day(i))
                     for i in range(1, 201)]),
    }
    codes_of = ("color", "size", "channel", "region", "tier", "fabric", "season", "brand",
                "unit", "tax")
    for n in range(codes):
        out[f"lkp_{codes_of[n % 10]}{n // 10 or ''}"] = (
            "code TEXT, description TEXT, sort_order INTEGER",
            [(f"{chr(65 + n)}{i}", f"Thing {n}-{i}", i) for i in range(1, 6 + n)])
    channels = ("web", "app", "email", "kiosk", "phone", "chat", "sms", "tv")
    for n in range(logs):
        out[f"{channels[n % 8]}{n // 8 or ''}_events"] = (
            "event_id INTEGER, customer_id INTEGER, event_type TEXT, happened_at TIMESTAMP, "
            "detail TEXT",
            [(i + 10_000 * n, 1 + (i * (n + 3)) % 300, ("view", "click", "buy")[i % 3],
              f"{day(i)} 1{i % 10}:00:00", None if i % 4 else "x") for i in range(1, 401)])
    for n in range(extra):
        out[f"misc_{n:03d}"] = (
            f"m{n}_key INTEGER, m{n}_label TEXT, m{n}_measure REAL",
            [(i * (n + 2), f"v{n}-{i}", i / (n + 1)) for i in range(1, 20 + n % 30)])
    return out


# Look-alike pairs a reader must see side by side, and pairs that aren't one thing.
PAIRS = (("sales", "sales_staging"), ("sales", "sales_2023"), ("sales", "sales_backup"),
         ("products", "product_catalog"), ("customers", "customer_master"),
         ("shipments", "shipments_lite"))
APART = (("customers", "customer_addresses"), ("sales", "returns"), ("sales", "stores"))


def write(path: Path, tables: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    for name, (cols, rows) in tables.items():
        con.execute(f'CREATE TABLE "{name}" ({cols})')
        if rows:
            con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(rows[0]))})',
                            rows)
    con.commit()
    con.close()
    return path


WORDS = ("alpha", "beta", "gamma", "delta", "omega", "sigma", "kappa", "theta", "zeta",
         "lambda")


def dense(n: int) -> dict:
    """`n` tables with the same four columns and the same 24 rows, named by
    two of ten words and a number: every name column holds the same values,
    and every table shares a word with a fifth of the others."""
    rows = [(i, f"n{i}", day(i % 28), i * 1.0) for i in range(1, 25)]
    return {f"{WORDS[k % 10]}_{WORDS[k // 10 % 10]}_{k}":
            ("id INTEGER, name TEXT, created_at DATE, amount REAL", rows) for k in range(n)}


def agreeing(n: int) -> dict:
    """`n` tables whose names share nothing, with three columns that hold
    the same 30 values in each and a fourth of their own: every pair agrees
    on three columns, and nothing else ties them."""
    return {f"t{k:03d}": (f"a INTEGER, b TEXT, c TEXT, own_{k} INTEGER",
                          [(i, f"v{i}", f"w{i}", i * k) for i in range(1, 31)])
            for k in range(n)}
