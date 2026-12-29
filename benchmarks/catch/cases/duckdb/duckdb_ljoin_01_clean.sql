-- Active shipments with their delivery timestamp.
SELECT
  s.shipment_id,
  s.status,
  e.event_at AS delivered_at
FROM shipments AS s
JOIN warehouses AS w ON w.warehouse_id = s.warehouse_id
LEFT JOIN carrier_events AS e
  ON e.shipment_id = s.shipment_id AND e.event_type = 'delivered'
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
ORDER BY s.shipment_id;
