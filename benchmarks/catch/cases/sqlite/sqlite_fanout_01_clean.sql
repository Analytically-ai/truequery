-- Revenue and item count per customer (items aggregated per order first).
WITH items_per_order AS (
  SELECT order_id, SUM(quantity) AS items_qty
  FROM order_items
  GROUP BY order_id
)
SELECT
  c.customer_id,
  c.full_name,
  SUM(o.amount_cents) AS revenue_cents,
  SUM(ipo.items_qty) AS items_sold
FROM customers AS c
JOIN orders AS o ON o.customer_id = c.customer_id
JOIN items_per_order AS ipo ON ipo.order_id = o.order_id
WHERE c.is_test = 0 AND o.status = 'completed'
GROUP BY c.customer_id, c.full_name
ORDER BY c.customer_id;
