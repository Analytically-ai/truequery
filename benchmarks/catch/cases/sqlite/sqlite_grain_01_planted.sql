-- One row per customer with current tier (missing is_current = 1 filter).
SELECT
  c.customer_id,
  c.full_name,
  h.tier
FROM customers AS c
JOIN customer_history AS h ON h.customer_id = c.customer_id
WHERE c.is_test = 0
ORDER BY c.customer_id;
