-- Shipments tagged priority (deprecated_tag is NULL in every row).
SELECT
  shipment_id,
  warehouse_id,
  deprecated_tag
FROM shipments
WHERE deprecated_tag = 'priority'
ORDER BY shipment_id;
