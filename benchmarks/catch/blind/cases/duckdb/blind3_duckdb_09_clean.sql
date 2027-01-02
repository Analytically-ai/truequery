-- How many reportable tickets created in June 2024 (New York time) are assigned to each current human agent, including agents with none?
WITH june_tickets AS (
    SELECT t.ticket_id, t.assignee_id
    FROM tickets t
    JOIN customers c ON c.customer_id = t.customer_id
    WHERE NOT c.is_internal
      AND t.status <> 'merged'
      AND timezone('America/New_York', timezone('UTC', t.created_at)) >= TIMESTAMP '2024-06-01'
      AND timezone('America/New_York', timezone('UTC', t.created_at)) <  TIMESTAMP '2024-07-01'
)
SELECT ag.agent_id, ag.agent_name, COUNT(jt.ticket_id) AS tickets
FROM agents ag
LEFT JOIN june_tickets jt ON jt.assignee_id = ag.agent_id
WHERE NOT ag.is_bot
  AND ag.left_at IS NULL
GROUP BY ag.agent_id, ag.agent_name
ORDER BY ag.agent_id;
