-- Employees not in audit_exclusions using NULL-safe NOT EXISTS.
SELECT
  e.emp_id,
  e.emp_name
FROM employees AS e
WHERE NOT EXISTS (
  SELECT 1 FROM audit_exclusions AS x WHERE x.emp_id = e.emp_id
)
ORDER BY e.emp_id;
