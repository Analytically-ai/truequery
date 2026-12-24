-- Active delivered freight cost excluding archived shipments.
SELECT
  SUM(freight_cost) AS active_freight_cost
FROM shipments
WHERE status = 'delivered' AND archived_at IS NULL;
