-- All non-test customers and their completed order counts (WHERE breaks LEFT JOIN).
SELECT
  c.customer_id,
  c.full_name,
  COUNT(o.order_id) AS completed_orders
FROM customers AS c
LEFT JOIN orders AS o ON o.customer_id = c.customer_id
WHERE c.is_test = 0 AND o.status = 'completed'
GROUP BY c.customer_id, c.full_name
ORDER BY c.customer_id;
