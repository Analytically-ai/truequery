-- Latest order per customer (missing deduplication to one row per customer).
SELECT
  c.customer_id,
  c.full_name,
  o.order_id,
  o.order_date
FROM customers AS c
JOIN orders AS o ON o.customer_id = c.customer_id
WHERE c.is_test = 0
ORDER BY c.customer_id, o.order_date DESC;
