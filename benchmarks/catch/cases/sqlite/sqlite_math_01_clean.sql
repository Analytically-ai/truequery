-- Completion rate (float-safe and zero-safe division).
SELECT
  1.0 * SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END)
    / NULLIF(COUNT(*), 0) AS completion_rate
FROM orders;
