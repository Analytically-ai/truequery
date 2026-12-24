-- Overall average order value computed directly over completed orders.
SELECT
  SUM(amount_cents) * 1.0 / NULLIF(COUNT(*), 0) AS overall_avg_cents
FROM orders
WHERE status = 'completed';
