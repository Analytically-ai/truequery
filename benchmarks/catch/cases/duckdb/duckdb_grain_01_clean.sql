-- Current monthly quota per warehouse.
SELECT
  w.warehouse_id,
  w.region,
  t.monthly_quota
FROM warehouses AS w
JOIN warehouse_targets AS t ON t.warehouse_id = w.warehouse_id
WHERE w.is_internal = FALSE AND t.is_current = TRUE
ORDER BY w.warehouse_id;
