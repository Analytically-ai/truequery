-- Total delivered freight across active external warehouses.
SELECT
  SUM(DISTINCT s.freight_cost) AS total_freight
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.status = 'delivered'
  AND s.archived_at IS NULL;
