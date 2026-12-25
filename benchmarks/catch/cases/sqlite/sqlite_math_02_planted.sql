-- Overall average completed order value across non-test customers.
WITH per_customer AS (
  SELECT o.customer_id, AVG(o.amount_cents) AS cust_avg
  FROM orders AS o
  JOIN customers AS c ON c.customer_id = o.customer_id
  WHERE c.is_test = 0 AND o.status = 'completed'
  GROUP BY o.customer_id
)
SELECT AVG(cust_avg) AS overall_avg_cents
FROM per_customer;
