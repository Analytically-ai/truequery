-- Logistics domain (DuckDB) for TrueQuery catch benchmark.
-- Original synthetic data; not derived from any external benchmark.
-- Business rules (see RULES.md):
--   - Exclude internal warehouses (warehouses.is_internal = TRUE) and
--     archived shipments (shipments.archived_at IS NOT NULL) from active
--     logistics totals, rates, and listings unless explicitly asked.

CREATE TABLE warehouses (
  warehouse_id INTEGER PRIMARY KEY,
  region VARCHAR NOT NULL,
  is_internal BOOLEAN NOT NULL
);

CREATE TABLE shipments (
  shipment_id INTEGER PRIMARY KEY,
  warehouse_id INTEGER NOT NULL,
  ship_date DATE NOT NULL,
  shipped_on TIMESTAMP NOT NULL,
  status VARCHAR NOT NULL,
  freight_cost INTEGER NOT NULL,
  archived_at TIMESTAMP,
  deprecated_tag VARCHAR
);

CREATE TABLE shipment_packages (
  package_id INTEGER PRIMARY KEY,
  shipment_id INTEGER NOT NULL,
  weight_kg INTEGER NOT NULL
);

CREATE TABLE carrier_events (
  event_id INTEGER PRIMARY KEY,
  shipment_id INTEGER NOT NULL,
  event_type VARCHAR NOT NULL,
  event_at TIMESTAMP NOT NULL
);

CREATE TABLE warehouse_targets (
  target_id INTEGER PRIMARY KEY,
  warehouse_id INTEGER NOT NULL,
  effective_from DATE NOT NULL,
  monthly_quota INTEGER NOT NULL,
  is_current BOOLEAN NOT NULL
);

CREATE TABLE blocked_warehouses (
  block_id INTEGER PRIMARY KEY,
  warehouse_id INTEGER
);

INSERT INTO warehouses VALUES
  (1, 'NORTH', FALSE),
  (2, 'SOUTH', FALSE),
  (3, 'EAST', FALSE),
  (4, 'INTERNAL', TRUE);

INSERT INTO shipments VALUES
  (501, 1, DATE '2026-02-01', TIMESTAMP '2026-02-01 08:30:00', 'delivered', 400, NULL, NULL),
  (502, 1, DATE '2026-02-28', TIMESTAMP '2026-02-28 21:15:00', 'delivered', 300, NULL, NULL),
  (503, 2, DATE '2026-02-10', TIMESTAMP '2026-02-10 13:00:00', 'delivered', 400, NULL, NULL),
  (504, 2, DATE '2026-02-14', TIMESTAMP '2026-02-14 09:45:00', 'cancelled', 250, NULL, NULL),
  (505, 3, DATE '2026-02-18', TIMESTAMP '2026-02-18 16:00:00', 'in_transit', 350, NULL, NULL),
  (506, 3, DATE '2026-02-05', TIMESTAMP '2026-02-05 11:00:00', 'delivered', 200, TIMESTAMP '2026-02-20 00:00:00', NULL),
  (507, 4, DATE '2026-02-12', TIMESTAMP '2026-02-12 07:00:00', 'delivered', 900, NULL, NULL);

INSERT INTO shipment_packages VALUES
  (1, 501, 10),
  (2, 501, 15),
  (3, 502, 8),
  (4, 503, 12),
  (5, 503, 6),
  (6, 503, 4),
  (7, 504, 5),
  (8, 505, 20),
  (9, 506, 9),
  (10, 507, 30);

INSERT INTO carrier_events VALUES
  (1, 501, 'picked_up', TIMESTAMP '2026-02-01 09:00:00'),
  (2, 501, 'delivered', TIMESTAMP '2026-02-02 14:00:00'),
  (3, 502, 'picked_up', TIMESTAMP '2026-02-28 22:00:00'),
  (4, 502, 'delivered', TIMESTAMP '2026-03-01 10:00:00'),
  (5, 503, 'picked_up', TIMESTAMP '2026-02-10 14:00:00'),
  (6, 503, 'delivered', TIMESTAMP '2026-02-11 17:00:00'),
  (7, 505, 'picked_up', TIMESTAMP '2026-02-18 17:00:00');

INSERT INTO warehouse_targets VALUES
  (1, 1, DATE '2025-01-01', 1000, FALSE),
  (2, 1, DATE '2026-01-01', 1500, TRUE),
  (3, 2, DATE '2025-01-01', 800, FALSE),
  (4, 2, DATE '2026-01-01', 1200, TRUE),
  (5, 3, DATE '2026-01-01', 900, TRUE),
  (6, 4, DATE '2026-01-01', 500, TRUE);

INSERT INTO blocked_warehouses VALUES
  (1, 4),
  (2, NULL);
