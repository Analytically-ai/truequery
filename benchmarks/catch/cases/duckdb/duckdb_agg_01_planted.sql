-- Total delivered freight (SUM(DISTINCT ...) drops duplicate legitimate 400 amounts).
SELECT
  SUM(DISTINCT freight_cost) AS total_freight
FROM shipments
WHERE status = 'delivered' AND archived_at IS NULL;
