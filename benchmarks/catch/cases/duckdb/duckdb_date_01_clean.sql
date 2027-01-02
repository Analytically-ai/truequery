-- February 2026 delivered shipments from external warehouses.
SELECT
  s.shipment_id,
  s.shipped_on,
  s.freight_cost
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
  AND s.shipped_on >= TIMESTAMP '2026-02-01 00:00:00'
  AND s.shipped_on < TIMESTAMP '2026-03-01 00:00:00'
  AND s.status = 'delivered'
ORDER BY s.shipment_id;
