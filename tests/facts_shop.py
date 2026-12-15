"""A shop with no declared keys and the traps `init --from-db --measure`
has to get right, for SQLite and MySQL. Every row is made by a formula, so
two builds see the same data. `SECRETS` are values that must show up in no
file outside the facts file, and some of them not even there."""

from __future__ import annotations

import sqlite3
from pathlib import Path

# In columns that look personal (by name or by their values): never stored.
PRIVATE = ("quinn.zebra@example.com", "ops.quartz@example.com", "+1 555 0100 771",
           "Vexley Quorndon", "Marla Quartzmann")
# In ordinary columns: only in a facts file with values.
LISTED = ("zz-awaiting-carrier", "zz-left-depot", "Zz Harbour Kiosk")
SECRETS = PRIVATE + LISTED
LONG = "zz-long-" + "n" * 300

INT, TEXT, MONEY, DATE, STAMP, CODE = (
    "INTEGER", "VARCHAR(400)", "DECIMAL(10,2)", "DATE", "DATETIME", "DECIMAL(12,0)")


def day(n: int, year: int = 2025) -> str:
    return f"{year}-{1 + n % 12:02d}-{1 + n % 28:02d}"


def tables() -> dict[str, tuple[list[tuple[str, str]], list[tuple]]]:
    """{table: ([(column, type)], rows)}."""
    customers = [(i, f"c{i}@example.com" if i > 2 else PRIVATE[i - 1],
                  PRIVATE[3 + i % 2], LISTED[2] if i % 3 else "Post",
                  day(i, 2024)) for i in range(1, 201)]
    # store ids are sparse: 7, 24, 41 …
    stores = [(17 * i + 7, f"S{i:03d}", f"Region {i % 4}") for i in range(40)]
    orders = [(i, 1 + (i * 37) % 190, 17 * ((i * 11) % 40) + 7,
               (LISTED[0], LISTED[1], "paid", "PAID", None)[i % 5],
               round(5 + (i * 7919) % 5000 / 100, 2), day(i),
               f"{day(i)} 10:{i % 60:02d}:00", PRIVATE[2] if i % 2 else PRIVATE[1])
              for i in range(1, 1001)]
    items = [(o, n, 1 + (o * 13 + n) % 60, 1 + (o + n) % 5)
             for o in range(1, 1001) for n in range(1, 2 + o % 4)]
    products = [(i, f"SKU-{i * 7 % 60:04d}", f"Thing {i}", round(i * 1.1, 2))
                for i in range(1, 61)]
    # last year's orders: one column renamed, fewer rows, half the ids
    archive = [(o[0], o[1], o[2], o[3], o[4], day(o[0], 2024), o[6], o[7])
               for o in orders[:500]]
    visits = [(1 + (i * 3) % 190, f"T{i % 9:02d}", i % 7) for i in range(1, 2001)]
    calls = [(1 + i % 11, f"T{i % 9:02d}", 1 + i % 50) for i in range(600)]
    staff = [(i, f"E-{i:04d}", None if i == 1 else (i + 3) // 4, i % 2)
             for i in range(1, 61)]
    legacy = [(i * 3 + 100000, 1 + i % 40) for i in range(300)]
    return {
        "customers": ([("id", INT), ("email", TEXT), ("full_name", TEXT),
                       ("branch", TEXT), ("joined", DATE)], customers),
        "stores": ([("store_no", INT), ("label", TEXT), ("region", TEXT)], stores),
        "orders": ([("order_id", INT), ("customer_id", INT), ("shop", INT),
                    ("status", TEXT), ("total", MONEY), ("order_date", DATE),
                    ("updated_at", STAMP), ("note", TEXT)], orders),
        "orders_archive": ([("order_id", INT), ("customer_id", INT), ("shop", INT),
                            ("status", TEXT), ("total", MONEY), ("placed_on", DATE),
                            ("updated_at", STAMP), ("note", TEXT)], archive),
        "order_items": ([("order_id", INT), ("line", INT), ("product_id", INT),
                         ("quantity", INT)], items),
        "products": ([("id", INT), ("sku", TEXT), ("title", TEXT),
                      ("price", MONEY)], products),
        "visits": ([("customer_id", INT), ("territory_code", TEXT),
                    ("pages", INT)], visits),
        "calls": ([("agent_no", INT), ("territory_code", TEXT),
                   ("minutes", INT)], calls),
        "staff": ([("staff_id", INT), ("badge", TEXT), ("manager_id", INT),
                   ("active", INT)], staff),
        # a DECIMAL that joins an INTEGER key, and all-empty columns
        "invoices": ([("order_id", CODE), ("po_number", TEXT), ("memo", TEXT)],
                     [(1 + i * 2, None, LONG if i % 2 else "ok") for i in range(400)]),
        "legacy_codes": ([("code", INT), ("product_id", INT)], legacy),
        # unique only because there are few rows
        "plans": ([("plan", TEXT), ("rank", INT)], [(f"p{i}", i) for i in range(6)]),
        "refunds": ([("refund_id", INT), ("order_id", INT), ("total", MONEY)], []),
        "Odd `name\" 表": ([("select", INT), ("total amount", INT), ("ключ", TEXT),
                           ("a`b\"c", INT)],
                          [(i, i % 3, f"k{i}", i % 2) for i in range(1, 31)]),
    }


def sqlite(path: Path, only=None, declare=False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    for name, (cols, rows) in tables().items():
        if only and name not in only:
            continue
        con.execute(create(name, cols, '"'))
        con.executemany(f"INSERT INTO {quote(name, chr(34))} VALUES "
                        f"({', '.join('?' * len(cols))})", rows)
    con.execute("CREATE VIEW paid AS SELECT * FROM orders WHERE status = 'paid'")
    con.commit()
    con.close()
    return path


def quote(name: str, q: str) -> str:
    return q + name.replace(q, q + q) + q


def create(name: str, cols, q: str) -> str:
    return (f"CREATE TABLE {quote(name, q)} ("
            + ", ".join(f"{quote(c, q)} {kind}" for c, kind in cols) + ")")


DATA_MD = """# DATA.md

```tq-config
connections:
  shop: {{{spec}}}
```
"""


def project(root: Path, spec: str = "kind: sqlite, path: data/shop.sqlite") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "DATA.md").write_text(DATA_MD.format(spec=spec), encoding="utf-8")
    return root
