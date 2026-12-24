-- February 2026 shipments using half-open timestamp bounds.
SELECT
  shipment_id,
  dispatched_at,
  freight_cost
FROM shipments
WHERE dispatched_at >= TIMESTAMP '2026-02-01 00:00:00'
  AND dispatched_at < TIMESTAMP '2026-03-01 00:00:00'
  AND status = 'delivered'
ORDER BY shipment_id;
