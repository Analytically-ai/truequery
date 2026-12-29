-- Customer 1 completed or pending orders.
WITH non_test_orders AS (
  SELECT
    o.order_id,
    o.customer_id,
    o.status,
    o.amount_cents
  FROM orders AS o
  JOIN customers AS c ON c.customer_id = o.customer_id
  WHERE c.is_test = 0
)
SELECT
  order_id,
  customer_id,
  status,
  amount_cents
FROM non_test_orders
WHERE (status = 'completed' OR status = 'pending') AND customer_id = 1
ORDER BY order_id;
