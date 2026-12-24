-- Active warehouse count and total delivered freight.
SELECT
  COUNT(DISTINCT warehouse_id) AS active_warehouses,
  SUM(freight_cost) AS total_freight
FROM shipments
WHERE status = 'delivered' AND archived_at IS NULL;
