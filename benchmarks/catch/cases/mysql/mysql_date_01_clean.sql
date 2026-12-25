-- April 2026 approved timesheets for active FTE employees.
SELECT
  t.sheet_id,
  t.logged_time,
  t.billed_amount
FROM timesheets AS t
JOIN employees AS e ON e.emp_id = t.emp_id
WHERE e.is_contractor = 0
  AND e.terminated_at IS NULL
  AND t.logged_time >= '2026-04-01 00:00:00'
  AND t.logged_time < '2026-05-01 00:00:00'
  AND t.status = 'approved'
ORDER BY t.sheet_id;
