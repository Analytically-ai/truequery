"""Write the smoke-test shop into a folder: a small SQLite database and its DATA.md.

    python make_shop.py <folder>

Standard library only. The folder gets exactly two things:

- data/shop.sqlite: customers, orders and order_items, each with a declared
  primary key. Several orders have more than one item, which is what makes
  the planted query count order amounts more than once.
- DATA.md: one SQLite connection in a tq-config block.

The same inputs give the same file every run (fixed rows, one transaction,
no timestamps). Only the SQLite library's version number in the file header
can differ between machines; the rows never do.

It refuses a folder that already holds a DATA.md or a data/shop.sqlite,
so it never overwrites anything.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

DATA_MD = """# Shop

The shop's database: one SQLite file.

- `customers`: one row per customer (`customer_id`).
- `orders`: one row per order (`order_id`); `amount` is the order's total.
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

CUSTOMERS = ((1, "Avery"), (2, "Blake"), (3, "Casey"), (4, "Devon"))

# (order_id, customer_id, amount): amounts are whole currency units.
ORDERS = (
    (101, 1, 120), (102, 1, 80), (103, 2, 200),
    (104, 3, 50), (105, 3, 70), (106, 4, 90),
)

# (item_id, order_id, quantity): orders 101, 103 and 105 have several items.
ITEMS = (
    (1, 101, 1), (2, 101, 2), (3, 101, 1),
    (4, 102, 1),
    (5, 103, 3), (6, 103, 1),
    (7, 104, 2),
    (8, 105, 1), (9, 105, 1),
    (10, 106, 4),
)


def make_shop(folder) -> Path:
    """Write the shop into `folder` (created if missing) and return it."""
    root = Path(folder)
    db = root / "data" / "shop.sqlite"
    data_md = root / "DATA.md"
    for existing in (db, data_md):
        if existing.exists() or existing.is_symlink():
            raise FileExistsError(f"{existing} already exists; pick an empty folder")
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
    # newline="\n": the same bytes on Windows as elsewhere.
    with open(data_md, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(DATA_MD)
    return root


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print("usage: python make_shop.py <folder>", file=sys.stderr)
        return 2
    try:
        root = make_shop(args[0])
    except FileExistsError as exc:
        print(f"make_shop: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {root / 'DATA.md'} and {root / 'data' / 'shop.sqlite'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
