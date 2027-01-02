-- February 2026 delivered shipments from external warehouses.
SELECT
  s.shipment_id,
  s.shipped_on,
  s.freight_cost
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
  AND s.shipped_on BETWEEN '2026-02-01' AND '2026-02-28'
  AND s.status = 'delivered'
ORDER BY s.shipment_id;
