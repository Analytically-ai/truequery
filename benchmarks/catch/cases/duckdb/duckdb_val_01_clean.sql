-- Active delivered or in-transit shipments.
SELECT
  s.shipment_id,
  s.status,
  s.freight_cost
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
  AND s.status IN ('delivered', 'in_transit')
ORDER BY s.shipment_id;
