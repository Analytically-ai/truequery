-- Overall average order value via unweighted AVG of per-customer averages.
WITH per_customer AS (
  SELECT customer_id, AVG(amount_cents) AS cust_avg
  FROM orders
  WHERE status = 'completed'
  GROUP BY customer_id
)
SELECT AVG(cust_avg) AS overall_avg_cents
FROM per_customer;
