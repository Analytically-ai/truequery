-- Retail subscription domain (SQLite) for TrueQuery catch benchmark.
-- Original synthetic data; not derived from any external benchmark.
-- Business rules (see RULES.md):
--   - Exclude test accounts (customers.is_test = 1) unless explicitly asked.
--   - Historical orders from closed accounts (deleted_at IS NOT NULL) count in
--     order revenue/counts; active-customer lists exclude deleted_at IS NOT NULL.

CREATE TABLE customers (
  customer_id INTEGER PRIMARY KEY,
  full_name TEXT NOT NULL,
  country TEXT NOT NULL,
  tier TEXT NOT NULL,
  is_test INTEGER NOT NULL,
  deleted_at TEXT,
  legacy_notes TEXT
);

CREATE TABLE customer_history (
  history_id INTEGER PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers (customer_id),
  tier TEXT NOT NULL,
  effective_from TEXT NOT NULL,
  is_current INTEGER NOT NULL
);

CREATE TABLE orders (
  order_id INTEGER PRIMARY KEY,
  customer_id INTEGER NOT NULL REFERENCES customers (customer_id),
  order_date TEXT NOT NULL,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  discount_code TEXT
);

CREATE TABLE order_items (
  item_id INTEGER PRIMARY KEY,
  order_id INTEGER NOT NULL REFERENCES orders (order_id),
  sku TEXT NOT NULL,
  quantity INTEGER NOT NULL,
  unit_price_cents INTEGER NOT NULL
);

CREATE TABLE payments (
  payment_id INTEGER PRIMARY KEY,
  order_id INTEGER NOT NULL REFERENCES orders (order_id),
  paid_at TEXT NOT NULL,
  status TEXT NOT NULL,
  amount_cents INTEGER NOT NULL
);

CREATE TABLE refunds (
  refund_id INTEGER PRIMARY KEY,
  order_id INTEGER REFERENCES orders (order_id),
  reason TEXT NOT NULL,
  amount_cents INTEGER NOT NULL
);

CREATE TABLE promo_blackouts (
  blackout_id INTEGER PRIMARY KEY,
  customer_id INTEGER
);

INSERT INTO customers VALUES
  (1, 'Maya Lin', 'USA', 'pro', 0, NULL, NULL),
  (2, 'Liam Patel', 'USA', 'basic', 0, NULL, NULL),
  (3, 'Sofia Rossi', 'DEU', 'pro', 0, NULL, NULL),
  (4, 'Noah Kim', 'GBR', 'basic', 0, NULL, NULL),
  (5, 'QA Bot', 'USA', 'pro', 1, NULL, NULL),
  (6, 'Closed Acct', 'CAN', 'basic', 0, '2026-01-15', NULL);

INSERT INTO customer_history VALUES
  (1, 1, 'basic', '2025-01-01', 0),
  (2, 1, 'pro', '2025-09-01', 1),
  (3, 2, 'basic', '2025-02-01', 1),
  (4, 3, 'basic', '2025-03-01', 0),
  (5, 3, 'pro', '2025-11-01', 1),
  (6, 4, 'basic', '2025-04-01', 1),
  (7, 5, 'pro', '2025-05-01', 1),
  (8, 6, 'basic', '2025-06-01', 1);

INSERT INTO orders VALUES
  (101, 1, '2026-01-10', '2026-01-10 09:15:00', 'completed', 12000, 'WELCOME'),
  (102, 1, '2026-01-31', '2026-01-31 18:45:00', 'completed', 8000, NULL),
  (103, 2, '2026-01-12', '2026-01-12 11:00:00', 'completed', 15000, NULL),
  (104, 2, '2026-01-20', '2026-01-20 14:30:00', 'cancelled', 6000, NULL),
  (105, 3, '2026-01-15', '2026-01-15 08:00:00', 'completed', 20000, 'VIP10'),
  (106, 4, '2026-01-25', '2026-01-25 16:20:00', 'pending', 5000, NULL),
  (107, 5, '2026-01-18', '2026-01-18 10:00:00', 'completed', 99000, NULL),
  (108, 6, '2026-01-05', '2026-01-05 12:00:00', 'completed', 4000, NULL);

INSERT INTO order_items VALUES
  (1, 101, 'BOOK-A', 1, 4000),
  (2, 101, 'BOOK-B', 2, 4000),
  (3, 102, 'PEN-C', 4, 2000),
  (4, 103, 'LAMP-D', 1, 10000),
  (5, 103, 'BULB-E', 2, 2500),
  (6, 104, 'MUG-F', 2, 3000),
  (7, 105, 'DESK-G', 1, 15000),
  (8, 105, 'MAT-H', 1, 5000),
  (9, 106, 'CABLE-I', 2, 2500),
  (10, 107, 'TEST-J', 1, 99000),
  (11, 108, 'CASE-K', 1, 4000);

INSERT INTO payments VALUES
  (201, 101, '2026-01-10 09:16:00', 'settled', 6000),
  (202, 101, '2026-01-10 09:17:00', 'settled', 6000),
  (203, 102, '2026-01-31 18:46:00', 'settled', 8000),
  (204, 103, '2026-01-12 11:02:00', 'settled', 15000),
  (205, 105, '2026-01-15 08:05:00', 'settled', 20000),
  (206, 106, '2026-01-25 16:25:00', 'failed', 5000),
  (207, 107, '2026-01-18 10:01:00', 'settled', 99000),
  (208, 108, '2026-01-05 12:01:00', 'settled', 4000);

INSERT INTO refunds VALUES
  (301, 104, 'customer_cancel', 6000),
  (302, NULL, 'goodwill_credit', 1500);

INSERT INTO promo_blackouts VALUES
  (1, 2),
  (2, NULL);
