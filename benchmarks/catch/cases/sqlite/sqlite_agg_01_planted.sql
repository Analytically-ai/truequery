-- Most recent completed order.
SELECT
  order_id,
  customer_id,
  created_at,
  amount_cents
FROM orders
WHERE status = 'completed'
LIMIT 1;
