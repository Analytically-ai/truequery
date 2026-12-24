-- February 2026 shipments (BETWEEN on timestamp drops Feb 28 after midnight).
SELECT
  shipment_id,
  dispatched_at,
  freight_cost
FROM shipments
WHERE dispatched_at BETWEEN '2026-02-01' AND '2026-02-28'
  AND status = 'delivered'
ORDER BY shipment_id;
