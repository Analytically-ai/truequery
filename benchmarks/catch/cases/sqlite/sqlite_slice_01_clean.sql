-- Non-test revenue broken down by completed vs cancelled orders.
SELECT
  SUM(CASE WHEN o.status = 'completed' THEN o.amount_cents ELSE 0 END) AS completed_cents,
  SUM(CASE WHEN o.status = 'cancelled' THEN o.amount_cents ELSE 0 END) AS cancelled_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
WHERE c.is_test = 0 AND c.deleted_at IS NULL;
