"""Build the offline SQLite demo shop and its two SQL queries.

Standard library only: no network, no account, no optional extras.
Keep the shop schema and rows in step with `smoke/make_shop.py` (which lives
outside the published wheel).
"""

from __future__ import annotations

import importlib.resources
import sqlite3
from pathlib import Path

DATA_MD = """# Demo shop

Small offline SQLite shop used by `truequery demo`.

- `customers`: one row per customer (`customer_id`).
- `orders`: one row per order (`order_id`); `amount` is the order total.
- `order_items`: one row per item line (`item_id`).

```tq-config
version: 1
stack: plain
connections:
  shop: {kind: sqlite, path: data/shop.sqlite}
default_connection: shop
```
"""

DDL = (
    "CREATE TABLE customers (\n"
    "  customer_id INTEGER PRIMARY KEY,\n"
    "  name TEXT NOT NULL\n"
    ")",
    "CREATE TABLE orders (\n"
    "  order_id INTEGER PRIMARY KEY,\n"
    "  customer_id INTEGER NOT NULL REFERENCES customers (customer_id),\n"
    "  amount INTEGER NOT NULL\n"
    ")",
    "CREATE TABLE order_items (\n"
    "  item_id INTEGER PRIMARY KEY,\n"
    "  order_id INTEGER NOT NULL REFERENCES orders (order_id),\n"
    "  quantity INTEGER NOT NULL\n"
    ")",
)

CUSTOMERS = (
    (1, "Avery"),
    (2, "Blake"),
    (3, "Casey"),
    (4, "Devon"),
)

# (order_id, customer_id, amount): whole currency units; true total is 610.
ORDERS = (
    (101, 1, 120),
    (102, 1, 80),
    (103, 2, 200),
    (104, 3, 50),
    (105, 3, 70),
    (106, 4, 90),
)

# (item_id, order_id, quantity): orders 101, 103 and 105 have several items,
# so joining orders directly to order_items inflates revenue from 610 to 1120.
ITEMS = (
    (1, 101, 1),
    (2, 101, 2),
    (3, 101, 1),
    (4, 102, 1),
    (5, 103, 3),
    (6, 103, 1),
    (7, 104, 2),
    (8, 105, 1),
    (9, 105, 1),
    (10, 106, 4),
)

PLANTED_NAME = "planted.sql"
FIXED_NAME = "fixed.sql"


def read_query(filename: str) -> str:
    """Read a bundled demo SQL file as UTF-8 text."""
    return (
        importlib.resources.files("truequery.demo")
        .joinpath(filename)
        .read_text(encoding="utf-8")
    )


def make_shop(folder: str | Path) -> Path:
    """Write data/shop.sqlite, DATA.md and both demo queries into `folder`.

    Refuses to overwrite existing demo files.
    """
    root = Path(folder)
    db = root / "data" / "shop.sqlite"
    data_md = root / "DATA.md"
    planted = root / PLANTED_NAME
    fixed = root / FIXED_NAME

    for existing in (db, data_md, planted, fixed):
        if existing.exists() or existing.is_symlink():
            raise FileExistsError(
                f"{existing} already exists; pick an empty folder"
            )

    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db), isolation_level=None)
    try:
        con.execute("PRAGMA journal_mode = DELETE")
        con.execute("BEGIN")
        for stmt in DDL:
            con.execute(stmt)
        con.executemany("INSERT INTO customers VALUES (?, ?)", CUSTOMERS)
        con.executemany("INSERT INTO orders VALUES (?, ?, ?)", ORDERS)
        con.executemany("INSERT INTO order_items VALUES (?, ?, ?)", ITEMS)
        con.execute("COMMIT")
    finally:
        con.close()

    with open(data_md, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(DATA_MD)
    with open(planted, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(read_query(PLANTED_NAME))
    with open(fixed, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(read_query(FIXED_NAME))
    return root
