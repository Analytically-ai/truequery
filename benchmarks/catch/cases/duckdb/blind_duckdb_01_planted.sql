-- For each region, what are the total freight cost and the total package weight of active shipments?
SELECT w.region,
       SUM(s.freight_cost) AS total_freight,
       SUM(p.weight_kg) AS total_weight_kg
FROM shipments s
JOIN warehouses w ON w.warehouse_id = s.warehouse_id
JOIN shipment_packages p ON p.shipment_id = s.shipment_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
GROUP BY w.region
ORDER BY w.region;
