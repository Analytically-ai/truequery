-- Eligible customers excluding promo_blackouts (NULL-safe NOT IN).
SELECT
  customer_id,
  full_name
FROM customers
WHERE is_test = 0
  AND customer_id NOT IN (
    SELECT customer_id FROM promo_blackouts WHERE customer_id IS NOT NULL
  )
ORDER BY customer_id;
