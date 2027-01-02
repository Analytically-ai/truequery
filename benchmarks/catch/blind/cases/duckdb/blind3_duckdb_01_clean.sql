-- How many reportable tickets were created on each New York calendar day from 2024-06-03 to 2024-06-09?
WITH tk AS (
    SELECT CAST(timezone('America/New_York', timezone('UTC', t.created_at)) AS DATE) AS ny_day
    FROM tickets t
    JOIN customers c ON c.customer_id = t.customer_id
    WHERE NOT c.is_internal
      AND t.status <> 'merged'
)
SELECT ny_day, COUNT(*) AS tickets
FROM tk
WHERE ny_day BETWEEN DATE '2024-06-03' AND DATE '2024-06-09'
GROUP BY ny_day
ORDER BY ny_day;
