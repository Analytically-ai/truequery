-- What is the first-response SLA attainment percentage by team for reportable tickets created in June 2024 (New York time)?
WITH first_human AS (
    SELECT e.ticket_id,
           arg_min(e.agent_id, e.event_at) AS first_agent_id,
           MIN(e.event_at) AS first_reply_at
    FROM ticket_events e
    JOIN agents ag ON ag.agent_id = e.agent_id
    WHERE e.event_type = 'agent_reply'
      AND NOT ag.is_bot
    GROUP BY e.ticket_id
),
scored AS (
    SELECT ag.team,
           ag.agent_id,
           epoch(f.first_reply_at - t.created_at) / 60 <= s.first_response_minutes AS met
    FROM tickets t
    JOIN customers c ON c.customer_id = t.customer_id
    JOIN first_human f ON f.ticket_id = t.ticket_id
    JOIN sla_targets s ON s.priority = t.priority
    JOIN agents ag ON ag.agent_id = f.first_agent_id
    WHERE NOT c.is_internal
      AND t.status <> 'merged'
      AND timezone('America/New_York', timezone('UTC', t.created_at)) >= TIMESTAMP '2024-06-01'
      AND timezone('America/New_York', timezone('UTC', t.created_at)) <  TIMESTAMP '2024-07-01'
),
per_agent AS (
    SELECT team, agent_id,
           COUNT(*) AS tickets,
           100 * COUNT(*) FILTER (WHERE met) / COUNT(*) AS attainment_pct
    FROM scored
    GROUP BY team, agent_id
)
SELECT team,
       SUM(tickets) AS tickets,
       ROUND(AVG(attainment_pct), 2) AS sla_attainment_pct
FROM per_agent
GROUP BY team
ORDER BY team;
