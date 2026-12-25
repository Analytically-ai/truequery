-- All timesheets with optional approval decision (filter in ON clause).
SELECT
  t.sheet_id,
  t.emp_id,
  a.decision
FROM timesheets AS t
LEFT JOIN approvals AS a
  ON a.sheet_id = t.sheet_id AND a.decision = 'approved'
ORDER BY t.sheet_id;
