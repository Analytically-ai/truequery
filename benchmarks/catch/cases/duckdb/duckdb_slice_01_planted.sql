-- Active delivered freight cost.
SELECT
  SUM(freight_cost) AS active_freight_cost
FROM shipments
WHERE status = 'delivered';
