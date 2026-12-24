-- All timesheets with optional approval decision (WHERE breaks LEFT JOIN).
SELECT
  t.sheet_id,
  t.emp_id,
  a.decision
FROM timesheets AS t
LEFT JOIN approvals AS a ON a.sheet_id = t.sheet_id
WHERE a.decision = 'approved'
ORDER BY t.sheet_id;
