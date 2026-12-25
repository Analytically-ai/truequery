-- SaaS billing domain (PostgreSQL 16) for TrueQuery catch benchmark.
-- Original synthetic data; not derived from any external benchmark.
-- Business rules (see RULES.md):
--   - Exclude sandbox accounts (accounts.is_sandbox = TRUE) from billing
--     totals, rates, and listings unless explicitly asked.

CREATE TABLE accounts (
  account_id INTEGER PRIMARY KEY,
  account_name TEXT NOT NULL,
  segment TEXT NOT NULL,
  is_sandbox BOOLEAN NOT NULL DEFAULT FALSE,
  legacy_code TEXT
);

CREATE TABLE account_plans (
  plan_row_id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts (account_id),
  plan_name TEXT NOT NULL,
  effective_date DATE NOT NULL,
  is_current BOOLEAN NOT NULL
);

CREATE TABLE invoices (
  invoice_id INTEGER PRIMARY KEY,
  account_id INTEGER NOT NULL REFERENCES accounts (account_id),
  invoice_date DATE NOT NULL,
  issued_at TIMESTAMP NOT NULL,
  status TEXT NOT NULL,
  subtotal_cents INTEGER NOT NULL
);

CREATE TABLE invoice_lines (
  line_id INTEGER PRIMARY KEY,
  invoice_id INTEGER NOT NULL REFERENCES invoices (invoice_id),
  feature TEXT NOT NULL,
  seats INTEGER NOT NULL
);

CREATE TABLE credits (
  credit_id INTEGER PRIMARY KEY,
  invoice_id INTEGER REFERENCES invoices (invoice_id),
  status TEXT NOT NULL,
  credit_cents INTEGER NOT NULL
);

CREATE TABLE suppressed_accounts (
  suppress_id INTEGER PRIMARY KEY,
  account_id INTEGER
);

INSERT INTO accounts VALUES
  (1, 'Alderbrook Health', 'enterprise', FALSE, NULL),
  (2, 'Cedar Labs', 'startup', FALSE, NULL),
  (3, 'Kestrel Cargo Co', 'midmarket', FALSE, NULL),
  (4, 'Demo Sandbox', 'enterprise', TRUE, NULL);

INSERT INTO account_plans VALUES
  (1, 1, 'midmarket', DATE '2025-01-01', FALSE),
  (2, 1, 'enterprise', DATE '2026-01-01', TRUE),
  (3, 2, 'startup', DATE '2025-06-01', TRUE),
  (4, 3, 'startup', DATE '2025-02-01', FALSE),
  (5, 3, 'midmarket', DATE '2025-10-01', TRUE),
  (6, 4, 'enterprise', DATE '2025-01-01', TRUE);

INSERT INTO invoices VALUES
  (1001, 1, DATE '2026-03-01', TIMESTAMP '2026-03-01 09:00:00', 'paid', 50000),
  (1002, 1, DATE '2026-03-31', TIMESTAMP '2026-03-31 19:30:00', 'paid', 30000),
  (1003, 2, DATE '2026-03-10', TIMESTAMP '2026-03-10 12:00:00', 'paid', 10000),
  (1004, 2, DATE '2026-03-15', TIMESTAMP '2026-03-15 15:00:00', 'void', 10000),
  (1005, 3, DATE '2026-03-20', TIMESTAMP '2026-03-20 10:00:00', 'open', 25000),
  (1006, 4, DATE '2026-03-05', TIMESTAMP '2026-03-05 08:00:00', 'paid', 90000);

INSERT INTO invoice_lines VALUES
  (1, 1001, 'core', 20),
  (2, 1001, 'analytics', 10),
  (3, 1002, 'core', 15),
  (4, 1003, 'core', 5),
  (5, 1003, 'support', 5),
  (6, 1004, 'core', 5),
  (7, 1005, 'core', 12),
  (8, 1006, 'core', 50);

INSERT INTO credits VALUES
  (1, 1001, 'applied', 5000),
  (2, 1003, 'pending', 2000),
  (3, NULL, 'applied', 1000);

INSERT INTO suppressed_accounts VALUES
  (1, 4),
  (2, NULL);
