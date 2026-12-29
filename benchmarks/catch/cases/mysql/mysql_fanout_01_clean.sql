-- Approved billing and hours per active employee.
WITH hours_per_sheet AS (
  SELECT sheet_id, SUM(hours) AS hours
  FROM sheet_entries
  GROUP BY sheet_id
)
SELECT
  t.emp_id,
  SUM(t.billed_amount) AS total_billed,
  SUM(h.hours) AS total_hours
FROM timesheets AS t
JOIN employees AS e ON e.emp_id = t.emp_id
JOIN hours_per_sheet AS h ON h.sheet_id = t.sheet_id
WHERE e.is_contractor = 0
  AND e.terminated_at IS NULL
  AND t.status = 'approved'
GROUP BY t.emp_id
ORDER BY t.emp_id;
