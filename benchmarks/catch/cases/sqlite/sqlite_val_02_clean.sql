-- US and German customers using ISO-3 codes.
SELECT
  customer_id,
  full_name,
  country
FROM customers
WHERE country IN ('USA', 'DEU') AND is_test = 0
ORDER BY customer_id;
