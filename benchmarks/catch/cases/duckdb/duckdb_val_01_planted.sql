-- Shipped freight (wrong status literal 'shipped').
SELECT
  shipment_id,
  freight_cost
FROM shipments
WHERE status = 'shipped'
ORDER BY shipment_id;
