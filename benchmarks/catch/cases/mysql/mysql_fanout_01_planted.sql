-- Approved billing and hours per employee (repeats multi-entry timesheets).
SELECT
  t.emp_id,
  SUM(t.billed_amount) AS total_billed,
  SUM(e.hours) AS total_hours
FROM timesheets AS t
JOIN sheet_entries AS e ON e.sheet_id = t.sheet_id
WHERE t.status = 'approved'
GROUP BY t.emp_id
ORDER BY t.emp_id;
