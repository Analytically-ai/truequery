-- Overall average freight cost per active delivered shipment across external warehouses.
WITH per_warehouse AS (
  SELECT s.warehouse_id, AVG(s.freight_cost) AS wh_avg_freight
  FROM shipments AS s
  JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
  WHERE w.is_internal = FALSE
    AND s.status = 'delivered'
    AND s.archived_at IS NULL
  GROUP BY s.warehouse_id
)
SELECT AVG(wh_avg_freight) AS avg_freight_cost
FROM per_warehouse;
