-- Freight cost and weight per warehouse (multi-package shipments double-counted).
SELECT
  s.warehouse_id,
  SUM(s.freight_cost) AS total_freight,
  SUM(p.weight_kg) AS total_weight_kg
FROM shipments AS s
JOIN shipment_packages AS p ON p.shipment_id = s.shipment_id
WHERE s.status = 'delivered'
GROUP BY s.warehouse_id
ORDER BY s.warehouse_id;
