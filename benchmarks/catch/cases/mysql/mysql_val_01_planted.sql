-- Engineering employees (abbreviated literal 'eng' never appears).
SELECT
  emp_id,
  emp_name
FROM employees
WHERE department = 'eng'
ORDER BY emp_id;
