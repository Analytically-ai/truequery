-- How many orders from real customers were created in January 2026?
SELECT COUNT(*) AS orders_in_january
FROM orders o
JOIN customers c ON c.customer_id = o.customer_id
WHERE c.is_test = 0
  AND o.created_at BETWEEN '2026-01-01' AND '2026-01-31';
