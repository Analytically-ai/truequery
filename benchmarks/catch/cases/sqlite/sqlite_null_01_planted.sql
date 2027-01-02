-- Active non-test customers eligible for promotions (excluding promo_blackouts).
SELECT
  customer_id,
  full_name
FROM customers
WHERE is_test = 0
  AND deleted_at IS NULL
  AND customer_id NOT IN (SELECT customer_id FROM promo_blackouts)
ORDER BY customer_id;
