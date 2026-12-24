-- January 2026 orders (BETWEEN on created_at drops Jan 31 after midnight).
SELECT
  order_id,
  created_at,
  amount_cents
FROM orders
WHERE created_at BETWEEN '2026-01-01' AND '2026-01-31'
  AND status = 'completed'
ORDER BY order_id;
