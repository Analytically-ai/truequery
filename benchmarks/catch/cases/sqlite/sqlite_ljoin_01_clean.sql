-- Orders with no settled payment (valid LEFT JOIN anti-join using IS NULL).
SELECT
  o.order_id,
  o.customer_id,
  o.amount_cents
FROM orders AS o
LEFT JOIN payments AS p
  ON p.order_id = o.order_id AND p.status = 'settled'
WHERE p.payment_id IS NULL
ORDER BY o.order_id;
