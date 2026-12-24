-- All shipments with their delivery timestamp (WHERE turns LEFT JOIN into INNER).
SELECT
  s.shipment_id,
  s.status,
  e.event_at AS delivered_at
FROM shipments AS s
LEFT JOIN carrier_events AS e ON e.shipment_id = s.shipment_id
WHERE e.event_type = 'delivered'
ORDER BY s.shipment_id;
