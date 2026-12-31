-- How many active shipments were delivered within 24 hours of being shipped?
SELECT COUNT(DISTINCT s.shipment_id) AS delivered_within_24h
FROM shipments s
JOIN warehouses w ON w.warehouse_id = s.warehouse_id
JOIN carrier_events e ON e.shipment_id = s.shipment_id AND e.event_type = 'delivered'
WHERE w.is_internal = FALSE
  AND s.archived_at IS NULL
  AND date_diff('day', s.shipped_on, e.event_at) <= 1;
