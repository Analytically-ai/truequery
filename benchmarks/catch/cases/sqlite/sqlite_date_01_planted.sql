-- January 2026 completed orders for non-test customers.
SELECT
  o.order_id,
  o.created_at,
  o.amount_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
WHERE c.is_test = 0
  AND o.created_at BETWEEN '2026-01-01' AND '2026-01-31'
  AND o.status = 'completed'
ORDER BY o.order_id;
