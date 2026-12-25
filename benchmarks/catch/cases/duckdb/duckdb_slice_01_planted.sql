-- Active delivered freight cost (forgets archived_at IS NULL filter).
SELECT
  SUM(freight_cost) AS active_freight_cost
FROM shipments
WHERE status = 'delivered';
