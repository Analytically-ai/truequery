-- Count of shipments tagged priority.
SELECT
  shipment_id,
  warehouse_id,
  deprecated_tag
FROM shipments
WHERE deprecated_tag = 'priority'
ORDER BY shipment_id;
