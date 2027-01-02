-- Active FTE engineering employees.
SELECT
  emp_id,
  emp_name
FROM employees
WHERE is_contractor = 0
  AND terminated_at IS NULL
  AND department = 'engineering'
ORDER BY emp_id;
