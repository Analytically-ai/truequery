-- Customer 1 completed or pending orders (properly parenthesized).
SELECT
  order_id,
  customer_id,
  status,
  amount_cents
FROM orders
WHERE (status = 'completed' OR status = 'pending') AND customer_id = 1
ORDER BY order_id;
