-- How many active customers (not test, not closed) are on each tier today?
SELECT h.tier, COUNT(DISTINCT c.customer_id) AS active_customers
FROM customers c
JOIN customer_history h ON h.customer_id = c.customer_id
WHERE c.is_test = 0
  AND c.deleted_at IS NULL
GROUP BY h.tier
ORDER BY h.tier;
