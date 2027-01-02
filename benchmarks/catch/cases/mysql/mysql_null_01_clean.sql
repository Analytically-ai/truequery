-- Active FTE employees not in audit exclusions.
SELECT
  e.emp_id,
  e.emp_name
FROM employees AS e
WHERE e.is_contractor = 0
  AND e.terminated_at IS NULL
  AND NOT EXISTS (
    SELECT 1 FROM audit_exclusions AS x WHERE x.emp_id = e.emp_id
  )
ORDER BY e.emp_id;
