-- Revenue and items sold per customer (fixed: aggregate order_items to one
-- row per order before joining to orders).
WITH items_per_order AS (
  SELECT order_id, SUM(quantity) AS items
  FROM order_items
  GROUP BY order_id
)
SELECT
  c.customer_id,
  c.name,
  SUM(o.amount) AS revenue,
  SUM(ipo.items) AS items_sold
FROM customers AS c
JOIN orders AS o ON o.customer_id = c.customer_id
JOIN items_per_order AS ipo ON ipo.order_id = o.order_id
GROUP BY c.customer_id, c.name
ORDER BY c.customer_id;
