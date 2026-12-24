-- Order revenue joined to settled payments (order 101 has 2 split payments).
SELECT
  o.customer_id,
  SUM(o.amount_cents) AS order_total_cents,
  SUM(p.amount_cents) AS settled_cents
FROM orders AS o
JOIN payments AS p ON p.order_id = o.order_id
WHERE o.status = 'completed' AND p.status = 'settled'
GROUP BY o.customer_id
ORDER BY o.customer_id;
