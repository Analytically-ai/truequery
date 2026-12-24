-- Latest order per customer using ROW_NUMBER() deduplication.
WITH ranked_orders AS (
  SELECT
    customer_id,
    order_id,
    order_date,
    ROW_NUMBER() OVER (
      PARTITION BY customer_id
      ORDER BY created_at DESC, order_id DESC
    ) AS rn
  FROM orders
)
SELECT
  c.customer_id,
  c.full_name,
  r.order_id,
  r.order_date
FROM customers AS c
JOIN ranked_orders AS r ON r.customer_id = c.customer_id
WHERE c.is_test = 0 AND r.rn = 1
ORDER BY c.customer_id;
