-- January 2026 orders (BETWEEN on pure date column order_date includes Jan 31).
SELECT
  order_id,
  order_date,
  amount_cents
FROM orders
WHERE order_date BETWEEN '2026-01-01' AND '2026-01-31'
  AND status = 'completed'
ORDER BY order_id;
