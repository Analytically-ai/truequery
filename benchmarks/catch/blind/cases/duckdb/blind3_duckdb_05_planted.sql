-- How many urgent or high priority reportable tickets were assigned to each agent?
SELECT ag.agent_name, COUNT(*) AS tickets
FROM tickets t
JOIN customers c ON c.customer_id = t.customer_id
JOIN agents ag ON ag.agent_id = t.assignee_id
WHERE NOT c.is_internal
  AND t.status <> 'merged'
  AND t.priority IN ('urgent', 'high')
GROUP BY ag.agent_name
ORDER BY ag.agent_name;
