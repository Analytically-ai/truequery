-- Current role per employee.
SELECT
  e.emp_id,
  e.emp_name,
  r.role_title
FROM employees AS e
JOIN employee_roles AS r ON r.emp_id = e.emp_id
WHERE e.terminated_at IS NULL
ORDER BY e.emp_id;
