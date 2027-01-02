-- What was the total handle time in minutes per team in June 2024 on reportable tickets?
SELECT ag.team, SUM(DISTINCT tl.minutes) AS handle_minutes
FROM time_logs tl
JOIN agents ag ON ag.agent_id = tl.agent_id
JOIN tickets t ON t.ticket_id = tl.ticket_id
JOIN customers c ON c.customer_id = t.customer_id
WHERE NOT c.is_internal
  AND t.status <> 'merged'
  AND tl.logged_on >= DATE '2024-06-01' AND tl.logged_on < DATE '2024-07-01'
GROUP BY ag.team
ORDER BY ag.team;
