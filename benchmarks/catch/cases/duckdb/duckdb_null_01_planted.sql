-- Active shipments tagged priority.
SELECT
  s.shipment_id,
  s.warehouse_id,
  s.deprecated_tag
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
  AND s.deprecated_tag = 'priority'
ORDER BY s.shipment_id;
