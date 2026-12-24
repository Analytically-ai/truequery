-- Eligible customers excluding promo_blackouts (nullable NOT IN trap).
SELECT
  customer_id,
  full_name
FROM customers
WHERE is_test = 0
  AND customer_id NOT IN (SELECT customer_id FROM promo_blackouts)
ORDER BY customer_id;
