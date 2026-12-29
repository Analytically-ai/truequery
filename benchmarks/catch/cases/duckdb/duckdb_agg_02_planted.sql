-- Combined delivered freight rows for warehouses 1 and 2.
SELECT freight_cost FROM shipments WHERE warehouse_id = 1 AND status = 'delivered' AND archived_at IS NULL
UNION
SELECT freight_cost FROM shipments WHERE warehouse_id = 2 AND status = 'delivered' AND archived_at IS NULL;
