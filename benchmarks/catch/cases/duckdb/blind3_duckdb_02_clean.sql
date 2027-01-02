-- What is the average first response time in minutes by priority for reportable tickets created in June 2024 (New York time)?
WITH first_human AS (
    SELECT e.ticket_id, MIN(e.event_at) AS first_reply_at
    FROM ticket_events e
    JOIN agents ag ON ag.agent_id = e.agent_id
    WHERE e.event_type = 'agent_reply'
      AND NOT ag.is_bot
    GROUP BY e.ticket_id
)
SELECT t.priority,
       COUNT(*) AS tickets_with_reply,
       ROUND(AVG(epoch(f.first_reply_at - t.created_at) / 60), 2) AS avg_frt_minutes
FROM tickets t
JOIN customers c ON c.customer_id = t.customer_id
JOIN first_human f ON f.ticket_id = t.ticket_id
WHERE NOT c.is_internal
  AND t.status <> 'merged'
  AND timezone('America/New_York', timezone('UTC', t.created_at)) >= TIMESTAMP '2024-06-01'
  AND timezone('America/New_York', timezone('UTC', t.created_at)) <  TIMESTAMP '2024-07-01'
GROUP BY t.priority
ORDER BY t.priority;
