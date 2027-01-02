-- Orders with no settled payment.
SELECT
  o.order_id,
  o.customer_id,
  o.amount_cents
FROM orders AS o
JOIN customers AS c ON c.customer_id = o.customer_id
LEFT JOIN payments AS p
  ON p.order_id = o.order_id AND p.status = 'settled'
WHERE c.is_test = 0 AND p.payment_id IS NULL
ORDER BY o.order_id;
