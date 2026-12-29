-- Active shipped freight.
SELECT
  s.shipment_id,
  s.freight_cost
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
  AND s.status = 'shipped'
ORDER BY s.shipment_id;
