-- Overall average freight cost per active delivered shipment across external warehouses.
SELECT
  CAST(SUM(s.freight_cost) AS DOUBLE) / NULLIF(COUNT(*), 0) AS avg_freight_cost
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.status = 'delivered'
  AND s.archived_at IS NULL;
