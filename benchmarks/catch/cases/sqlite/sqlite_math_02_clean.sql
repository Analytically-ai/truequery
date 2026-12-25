-- Overall average completed order value across non-test customers.
SELECT
  SUM(o.amount_cents) * 1.0 / NULLIF(COUNT(*), 0) AS overall_avg_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
WHERE c.is_test = 0 AND o.status = 'completed';
