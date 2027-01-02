-- Which customers are in the top 3 by number of reportable tickets, including ties?
WITH counts AS (
    SELECT c.customer_id, c.company, COUNT(*) AS tickets
    FROM tickets t
    JOIN customers c ON c.customer_id = t.customer_id
    WHERE NOT c.is_internal
      AND t.status <> 'merged'
    GROUP BY c.customer_id, c.company
),
ranked AS (
    SELECT company, tickets, ROW_NUMBER() OVER (ORDER BY tickets DESC, company) AS rnk
    FROM counts
)
SELECT company, tickets, rnk
FROM ranked
WHERE rnk <= 3
ORDER BY rnk, company;
