-- US customers (table uses ISO-3 'USA', not 'US').
SELECT
  customer_id,
  full_name
FROM customers
WHERE country = 'US' AND is_test = 0
ORDER BY customer_id;
