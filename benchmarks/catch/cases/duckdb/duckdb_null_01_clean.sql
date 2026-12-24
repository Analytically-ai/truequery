-- Carrier event count per shipment (COUNT(right.key) returns 0 for unmatched).
SELECT
  s.shipment_id,
  COUNT(e.event_id) AS event_count
FROM shipments AS s
LEFT JOIN carrier_events AS e ON e.shipment_id = s.shipment_id
GROUP BY s.shipment_id
ORDER BY s.shipment_id;
