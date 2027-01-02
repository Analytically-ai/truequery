-- What is the overall CSAT percentage across reportable tickets?
WITH latest AS (
    SELECT r.ticket_id, r.score
    FROM csat_responses r
    WHERE r.score IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY r.ticket_id ORDER BY r.submitted_at DESC) = 1
)
SELECT COUNT(*) AS rated_tickets,
       COUNT(*) FILTER (WHERE l.score >= 4) AS satisfied_tickets,
       ROUND(100.0 * COUNT(*) FILTER (WHERE l.score >= 4) / COUNT(*), 2) AS csat_pct
FROM latest l
JOIN tickets t ON t.ticket_id = l.ticket_id
JOIN customers c ON c.customer_id = t.customer_id
WHERE NOT c.is_internal
  AND t.status <> 'merged';
