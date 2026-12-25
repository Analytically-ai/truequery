-- Net revenue across all orders (forgets to exclude test accounts and cancelled orders).
SELECT
  SUM(o.amount_cents) AS net_revenue_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id;
