-- Delivery rate using integer floor division (// truncates 5 // 7 to 0).
SELECT
  SUM(CASE WHEN status = 'delivered' THEN 1 ELSE 0 END) // COUNT(*) AS delivery_rate
FROM shipments;
