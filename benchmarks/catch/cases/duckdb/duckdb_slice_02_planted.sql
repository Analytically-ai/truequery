-- External warehouse freight (forgets WHERE w.is_internal = FALSE).
SELECT
  w.region,
  SUM(s.freight_cost) AS total_freight
FROM warehouses AS w
JOIN shipments AS s ON s.warehouse_id = w.warehouse_id
WHERE s.status = 'delivered' AND s.archived_at IS NULL
GROUP BY w.region
ORDER BY w.region;
