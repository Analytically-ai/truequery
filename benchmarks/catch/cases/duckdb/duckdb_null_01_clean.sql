-- Carrier event count per active shipment.
SELECT
  s.shipment_id,
  COUNT(e.event_id) AS event_count
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
LEFT JOIN carrier_events AS e ON e.shipment_id = s.shipment_id
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
GROUP BY s.shipment_id
ORDER BY s.shipment_id;
