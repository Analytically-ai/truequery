-- Active FTE approved billing (forgets is_contractor = 0 and terminated_at IS NULL).
SELECT
  SUM(t.billed_amount) AS fte_billed_amount
FROM timesheets AS t
JOIN employees AS e ON e.emp_id = t.emp_id
WHERE t.status = 'approved';
