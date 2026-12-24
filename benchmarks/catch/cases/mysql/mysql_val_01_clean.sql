-- Engineering employees.
SELECT
  emp_id,
  emp_name
FROM employees
WHERE department = 'engineering'
ORDER BY emp_id;
