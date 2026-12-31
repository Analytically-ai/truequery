-- On average, how many carrier events does an active shipment have?
WITH per_shipment AS (
  SELECT s.shipment_id, COUNT(e.event_id) AS n_events
  FROM shipments s
  JOIN warehouses w ON w.warehouse_id = s.warehouse_id
  LEFT JOIN carrier_events e ON e.shipment_id = s.shipment_id
  WHERE w.is_internal = FALSE
    AND s.archived_at IS NULL
  GROUP BY s.shipment_id
)
SELECT AVG(n_events) AS avg_events_per_shipment
FROM per_shipment;
