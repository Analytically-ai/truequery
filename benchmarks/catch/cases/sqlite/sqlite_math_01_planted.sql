-- Order completion rate across non-test customer orders.
SELECT
  SUM(CASE WHEN o.status = 'completed' THEN 1 ELSE 0 END) / COUNT(*) AS completion_rate
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
WHERE c.is_test = 0;
