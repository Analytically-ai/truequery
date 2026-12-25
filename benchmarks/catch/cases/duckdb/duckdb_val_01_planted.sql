-- Shipped freight.
SELECT
  shipment_id,
  freight_cost
FROM shipments
WHERE status = 'shipped'
ORDER BY shipment_id;
