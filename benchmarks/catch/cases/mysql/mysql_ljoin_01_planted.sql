-- Active FTE timesheets with their approval decision, if approved (NULL otherwise).
SELECT
  t.sheet_id,
  t.emp_id,
  a.decision
FROM timesheets AS t
JOIN employees AS e ON e.emp_id = t.emp_id
LEFT JOIN approvals AS a ON a.sheet_id = t.sheet_id
WHERE e.is_contractor = 0
  AND e.terminated_at IS NULL
  AND a.decision = 'approved'
ORDER BY t.sheet_id;
