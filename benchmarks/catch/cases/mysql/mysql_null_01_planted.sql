-- Approval count per timesheet (COUNT(*) overcounts unmatched LEFT JOIN rows).
SELECT
  t.sheet_id,
  COUNT(*) AS approval_count
FROM timesheets AS t
LEFT JOIN approvals AS a ON a.sheet_id = t.sheet_id
GROUP BY t.sheet_id
ORDER BY t.sheet_id;
