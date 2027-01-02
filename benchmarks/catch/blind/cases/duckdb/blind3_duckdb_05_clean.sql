-- How many urgent or high priority reportable tickets were assigned to each agent?
SELECT ag.agent_id, ag.agent_name, ag.team, COUNT(*) AS tickets
FROM tickets t
JOIN customers c ON c.customer_id = t.customer_id
JOIN agents ag ON ag.agent_id = t.assignee_id
WHERE NOT c.is_internal
  AND t.status <> 'merged'
  AND t.priority IN ('urgent', 'high')
GROUP BY ag.agent_id, ag.agent_name, ag.team
ORDER BY ag.agent_id;
