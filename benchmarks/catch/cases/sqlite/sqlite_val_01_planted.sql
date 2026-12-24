-- Completed orders (wrong casing and spelling 'Complete').
SELECT
  order_id,
  customer_id,
  amount_cents
FROM orders
WHERE status = 'Complete'
ORDER BY order_id;
