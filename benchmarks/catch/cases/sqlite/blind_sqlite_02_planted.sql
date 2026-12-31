-- Which active customers (not test, not closed) are eligible for promotions, i.e. not on the promo blackout list?
SELECT c.customer_id, c.full_name
FROM customers c
WHERE c.is_test = 0
  AND c.deleted_at IS NULL
  AND c.customer_id NOT IN (SELECT b.customer_id FROM promo_blackouts b)
ORDER BY c.customer_id;
