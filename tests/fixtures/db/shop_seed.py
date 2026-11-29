"""The fixture shop: the same small, deterministic tables for Postgres,
SQLite and DuckDB, with the traps the 0.3 result checks must catch (and
must stay quiet on). Pure stdlib. `expected()` gives the true answers,
so a test can assert a check against them.

Traps:
- fan-out: orders joined to order_items repeats each order once per item,
  so SUM(o.amount) over the join is too big;
- outer join: users with no orders get NULL-extended rows (a LEFT JOIN that
  must not look like fan-out);
- all-NULL column: orders.discount_code is NULL in every row;
- empty result: no order has status 'refunded';
- no key: raw_clicks has no primary key and repeats rows;
- statuses: orders.status has a value ('lost') outside the documented set;
- time zones: orders.created_at is UTC text, users.signup_local is naive
  local time.
"""

USERS = [  # id, name, country, signup_local (naive), active
    (1, "Ann", "DE", "2025-01-03 09:00:00", 1),
    (2, "Bob", "FR", "2025-01-05 18:30:00", 1),
    (3, "Cy", "DE", "2025-02-11 08:15:00", 0),
    (4, "Di", "US", "2025-02-20 23:45:00", 1),
    (5, "Ed", "US", "2025-03-01 12:00:00", 1),   # no orders
    (6, "Fay", "FR", "2025-03-02 07:10:00", 1),  # no orders
]
ORDERS = [  # id, user_id, amount (cents), status, created_at (UTC), discount_code
    (101, 1, 5000, "paid", "2025-03-01T10:00:00Z", None),
    (102, 1, 2500, "paid", "2025-03-02T11:00:00Z", None),
    (103, 2, 12000, "paid", "2025-03-03T12:00:00Z", None),
    (104, 3, 800, "failed", "2025-03-04T13:00:00Z", None),
    (105, 4, 4300, "paid", "2025-03-05T14:00:00Z", None),
    (106, 4, 999, "lost", "2025-03-06T15:00:00Z", None),
]
ORDER_ITEMS = [  # order_id, sku, qty: 101 has 3 items, 103 has 2
    (101, "A", 1), (101, "B", 2), (101, "C", 1),
    (102, "A", 1),
    (103, "B", 1), (103, "D", 4),
    (104, "C", 1),
    (105, "A", 2),
    (106, "E", 1),
]
RAW_CLICKS = [  # user_id, page, ts: no key, row 2 repeats row 1
    (1, "/home", "2025-03-01T10:00:00Z"),
    (1, "/home", "2025-03-01T10:00:00Z"),
    (2, "/cart", "2025-03-01T10:05:00Z"),
]

TABLES = {
    "users": (("id INTEGER PRIMARY KEY", "name TEXT NOT NULL",
               "country TEXT NOT NULL", "signup_local TEXT NOT NULL",
               "active INTEGER NOT NULL"), USERS),
    "orders": (("id INTEGER PRIMARY KEY",
                "user_id INTEGER NOT NULL REFERENCES users(id)",
                "amount INTEGER NOT NULL", "status TEXT NOT NULL",
                "created_at TEXT NOT NULL", "discount_code TEXT"), ORDERS),
    "order_items": (("order_id INTEGER NOT NULL REFERENCES orders(id)",
                     "sku TEXT NOT NULL", "qty INTEGER NOT NULL",
                     "PRIMARY KEY (order_id, sku)"), ORDER_ITEMS),
    "raw_clicks": (("user_id INTEGER", "page TEXT", "ts TEXT"), RAW_CLICKS),
}
ORDER = ("users", "orders", "order_items", "raw_clicks")


def literal(v):
    if v is None:
        return "NULL"
    if isinstance(v, int):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def ddl(schema=None):
    """CREATE TABLE + INSERT statements, portable across the three."""
    prefix = f"{schema}." if schema else ""
    out = []
    for name in ORDER:
        cols, rows = TABLES[name]
        cols = [c.replace("REFERENCES ", f"REFERENCES {prefix}") for c in cols]
        out.append(f"CREATE TABLE {prefix}{name} ({', '.join(cols)});")
        for row in rows:
            out.append(f"INSERT INTO {prefix}{name} VALUES "
                       f"({', '.join(literal(v) for v in row)});")
    return out


def expected():
    """The true answers, for tests to assert against."""
    items = {}
    for oid, _, _ in ORDER_ITEMS:
        items[oid] = items.get(oid, 0) + 1
    true_revenue = sum(o[2] for o in ORDERS if o[3] == "paid")
    fanned = sum(o[2] * items.get(o[0], 0) for o in ORDERS if o[3] == "paid")
    with_orders = {o[1] for o in ORDERS}
    return {
        "paid_revenue_cents": true_revenue,
        "paid_revenue_cents_if_fanned_out_by_items": fanned,
        "order_rows": len(ORDERS),
        "order_item_rows": len(ORDER_ITEMS),
        "orders_joined_to_items_rows": len(ORDER_ITEMS),
        "users": len(USERS),
        "users_without_orders": sorted(u[0] for u in USERS
                                       if u[0] not in with_orders),
        "users_left_join_orders_rows": len(ORDERS) + sum(
            1 for u in USERS if u[0] not in with_orders),
        "discount_code_all_null": True,
        "refunded_orders": 0,
        "raw_clicks_duplicate_rows": 1,
        "documented_statuses": ["paid", "failed"],
        "undocumented_statuses_present": ["lost"],
    }
