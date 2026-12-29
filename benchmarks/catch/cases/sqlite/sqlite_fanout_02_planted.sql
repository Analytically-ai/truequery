-- Completed order revenue and settled payment total per customer.
SELECT
  o.customer_id,
  SUM(o.amount_cents) AS order_total_cents,
  SUM(p.amount_cents) AS settled_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
JOIN payments AS p ON p.order_id = o.order_id
WHERE c.is_test = 0
  AND o.status = 'completed'
  AND p.status = 'settled'
GROUP BY o.customer_id
ORDER BY o.customer_id;
