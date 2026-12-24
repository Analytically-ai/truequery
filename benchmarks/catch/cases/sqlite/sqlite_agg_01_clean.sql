-- Most recent completed order with deterministic tie-breaker.
SELECT
  order_id,
  customer_id,
  created_at,
  amount_cents
FROM orders
WHERE status = 'completed'
ORDER BY created_at DESC, order_id DESC
LIMIT 1;
