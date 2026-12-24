-- Delivery rate with DOUBLE cast and NULLIF guard.
SELECT
  CAST(SUM(CASE WHEN status = 'delivered' THEN 1 ELSE 0 END) AS DOUBLE)
    / NULLIF(COUNT(*), 0) AS delivery_rate
FROM shipments;
