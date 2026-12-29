-- Most recent completed order.
SELECT
  o.order_id,
  o.customer_id,
  o.created_at,
  o.amount_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
WHERE c.is_test = 0 AND o.status = 'completed'
ORDER BY o.created_at DESC, o.order_id DESC
LIMIT 1;
