-- What is the delivery rate (share of active shipments with status delivered)?
SELECT AVG(CASE WHEN s.status = 'delivered' THEN 1.0 ELSE 0.0 END) AS delivery_rate
FROM shipments s
JOIN warehouses w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL;
