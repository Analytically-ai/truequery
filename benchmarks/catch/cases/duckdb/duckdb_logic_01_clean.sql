-- Freight cost tiering (descending threshold order).
SELECT
  shipment_id,
  freight_cost,
  CASE
    WHEN freight_cost >= 400 THEN 'high'
    WHEN freight_cost >= 200 THEN 'medium'
    ELSE 'low'
  END AS cost_band
FROM shipments
ORDER BY shipment_id;
