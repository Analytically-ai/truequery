-- What is the average resolution time in hours by priority for reportable tickets that are currently solved or closed?
WITH status_events AS (
    SELECT ticket_id, event_at, new_status
    FROM ticket_events
    WHERE event_type = 'status_change'
),
current_status AS (
    SELECT ticket_id, arg_max(new_status, event_at) AS current_status
    FROM status_events
    GROUP BY ticket_id
),
final_solve AS (
    SELECT ticket_id, MAX(event_at) AS solved_at
    FROM status_events
    WHERE new_status = 'solved'
    GROUP BY ticket_id
)
SELECT t.priority,
       COUNT(*) AS resolved_tickets,
       ROUND(AVG(date_diff('hour', t.created_at, fs.solved_at)), 2) AS avg_resolution_hours
FROM tickets t
JOIN customers c ON c.customer_id = t.customer_id
JOIN current_status cs ON cs.ticket_id = t.ticket_id
JOIN final_solve fs ON fs.ticket_id = t.ticket_id
WHERE NOT c.is_internal
  AND t.status <> 'merged'
  AND cs.current_status IN ('solved', 'closed')
GROUP BY t.priority
ORDER BY t.priority;
