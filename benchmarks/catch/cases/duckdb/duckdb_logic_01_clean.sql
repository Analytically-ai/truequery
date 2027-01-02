-- Freight cost tiering for active shipments.
SELECT
  s.shipment_id,
  s.freight_cost,
  CASE
    WHEN s.freight_cost >= 400 THEN 'high'
    WHEN s.freight_cost >= 200 THEN 'medium'
    ELSE 'low'
  END AS cost_band
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
ORDER BY s.shipment_id;
