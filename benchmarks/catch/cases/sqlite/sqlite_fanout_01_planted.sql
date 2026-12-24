-- Revenue and item count per customer (double-counts multi-item orders).
SELECT
  c.customer_id,
  c.full_name,
  SUM(o.amount_cents) AS revenue_cents,
  SUM(i.quantity) AS items_sold
FROM customers AS c
JOIN orders AS o ON o.customer_id = c.customer_id
JOIN order_items AS i ON i.order_id = o.order_id
WHERE c.is_test = 0 AND o.status = 'completed'
GROUP BY c.customer_id, c.full_name
ORDER BY c.customer_id;
