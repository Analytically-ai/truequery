-- Active FTE timesheets with optional approval decision.
SELECT
  t.sheet_id,
  t.emp_id,
  a.decision
FROM timesheets AS t
JOIN employees AS e ON e.emp_id = t.emp_id
LEFT JOIN approvals AS a
  ON a.sheet_id = t.sheet_id AND a.decision = 'approved'
WHERE e.is_contractor = 0
  AND e.terminated_at IS NULL
ORDER BY t.sheet_id;
