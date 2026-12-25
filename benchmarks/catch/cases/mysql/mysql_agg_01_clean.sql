-- Each timesheet alongside employee's latest billed amount (explicit window frame).
SELECT
  sheet_id,
  emp_id,
  work_date,
  billed_amount,
  LAST_VALUE(billed_amount) OVER (
    PARTITION BY emp_id
    ORDER BY work_date, sheet_id
    ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
  ) AS latest_billed_amount
FROM timesheets
WHERE status = 'approved'
ORDER BY emp_id, work_date;
