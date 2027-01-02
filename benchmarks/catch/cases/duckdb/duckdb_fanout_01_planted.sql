-- Delivered freight cost and package weight per external warehouse.
SELECT
  s.warehouse_id,
  SUM(s.freight_cost) AS total_freight,
  SUM(p.weight_kg) AS total_weight_kg
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
JOIN shipment_packages AS p ON p.shipment_id = s.shipment_id
WHERE w.is_internal = FALSE
  AND s.status = 'delivered'
  AND s.archived_at IS NULL
GROUP BY s.warehouse_id
ORDER BY s.warehouse_id;
