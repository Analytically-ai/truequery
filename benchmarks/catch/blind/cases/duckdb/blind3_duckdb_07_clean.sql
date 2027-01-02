-- How many reportable tickets are in each current status according to the event log?
WITH last_status AS (
    SELECT DISTINCT
           e.ticket_id,
           LAST_VALUE(e.new_status) OVER (
               PARTITION BY e.ticket_id ORDER BY e.event_at
               ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS current_status
    FROM ticket_events e
    WHERE e.event_type = 'status_change'
)
SELECT ls.current_status, COUNT(*) AS tickets
FROM last_status ls
JOIN tickets t ON t.ticket_id = ls.ticket_id
JOIN customers c ON c.customer_id = t.customer_id
WHERE NOT c.is_internal
  AND t.status <> 'merged'
GROUP BY ls.current_status
ORDER BY ls.current_status;
