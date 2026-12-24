-- Active or delivered shipments.
SELECT
  shipment_id,
  status,
  freight_cost
FROM shipments
WHERE status IN ('delivered', 'in_transit')
ORDER BY shipment_id;
