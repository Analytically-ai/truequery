-- Completed order revenue.
SELECT
  SUM(o.amount_cents) AS completed_revenue_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
WHERE o.status = 'completed';
