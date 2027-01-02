-- Total delivered package weight per external region.
SELECT
  w.region,
  SUM(p.weight_kg) AS total_weight_kg
FROM warehouses AS w
JOIN shipments AS s ON s.warehouse_id = w.warehouse_id
JOIN shipment_packages AS p ON p.shipment_id = s.shipment_id
WHERE w.is_internal = FALSE
  AND s.status = 'delivered'
  AND s.archived_at IS NULL
GROUP BY w.region
ORDER BY w.region;
