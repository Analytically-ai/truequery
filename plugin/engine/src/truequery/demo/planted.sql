-- Revenue and items sold per customer (buggy: joins orders to order_items
-- before summing, so multi-item orders are counted more than once).
SELECT
  c.customer_id,
  c.name,
  SUM(o.amount) AS revenue,
  SUM(i.quantity) AS items_sold
FROM customers AS c
JOIN orders AS o ON o.customer_id = c.customer_id
JOIN order_items AS i ON i.order_id = o.order_id
GROUP BY c.customer_id, c.name
ORDER BY c.customer_id;
