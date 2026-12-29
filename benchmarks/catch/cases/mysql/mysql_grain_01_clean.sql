-- Current role per active employee.
SELECT
  e.emp_id,
  e.emp_name,
  r.role_title
FROM employees AS e
JOIN employee_roles AS r ON r.emp_id = e.emp_id
WHERE e.is_contractor = 0 AND e.terminated_at IS NULL AND r.is_current = 1
ORDER BY e.emp_id;
