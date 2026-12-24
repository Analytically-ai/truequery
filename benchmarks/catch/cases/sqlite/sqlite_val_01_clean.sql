-- Completed orders (matches actual value 'completed').
SELECT
  order_id,
  customer_id,
  amount_cents
FROM orders
WHERE status = 'completed'
ORDER BY order_id;
