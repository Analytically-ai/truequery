-- Active FTE approved billing.
SELECT
  SUM(t.billed_amount) AS fte_billed_amount
FROM timesheets AS t
JOIN employees AS e ON e.emp_id = t.emp_id
WHERE e.is_contractor = 0
  AND e.terminated_at IS NULL
  AND t.status = 'approved';
