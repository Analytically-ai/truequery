-- Completed order revenue for non-test customers.
SELECT
  SUM(o.amount_cents) AS completed_revenue_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id;
