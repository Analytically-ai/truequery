-- Freight cost tiering (unreachable CASE branch: >= 200 shadows >= 400).
SELECT
  shipment_id,
  freight_cost,
  CASE
    WHEN freight_cost >= 200 THEN 'medium'
    WHEN freight_cost >= 400 THEN 'high'
    ELSE 'low'
  END AS cost_band
FROM shipments
ORDER BY shipment_id;
