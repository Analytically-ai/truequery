-- Total items sold per country (only sums the many-side table order_items).
SELECT
  c.country,
  SUM(i.quantity) AS total_units
FROM customers AS c
JOIN orders AS o ON o.customer_id = c.customer_id
JOIN order_items AS i ON i.order_id = o.order_id
WHERE c.is_test = 0 AND o.status = 'completed'
GROUP BY c.country
ORDER BY c.country;
