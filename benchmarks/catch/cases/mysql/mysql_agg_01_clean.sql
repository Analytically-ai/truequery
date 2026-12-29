-- Each active FTE timesheet alongside the employee's latest billed amount.
SELECT
  t.sheet_id,
  t.emp_id,
  t.work_date,
  t.billed_amount,
  LAST_VALUE(t.billed_amount) OVER (
    PARTITION BY t.emp_id
    ORDER BY t.work_date, t.sheet_id
    ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
  ) AS latest_billed_amount
FROM timesheets AS t
JOIN employees AS e ON e.emp_id = t.emp_id
WHERE e.is_contractor = 0
  AND e.terminated_at IS NULL
  AND t.status = 'approved'
ORDER BY t.emp_id, t.work_date;
