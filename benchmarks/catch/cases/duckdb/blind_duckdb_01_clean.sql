-- For each region, what are the total freight cost and the total package weight of active shipments?
WITH pkg AS (
  SELECT shipment_id, SUM(weight_kg) AS weight_kg
  FROM shipment_packages
  GROUP BY shipment_id
)
SELECT w.region,
       SUM(s.freight_cost) AS total_freight,
       SUM(COALESCE(pkg.weight_kg, 0)) AS total_weight_kg
FROM shipments s
JOIN warehouses w ON w.warehouse_id = s.warehouse_id
LEFT JOIN pkg ON pkg.shipment_id = s.shipment_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
GROUP BY w.region
ORDER BY w.region;
