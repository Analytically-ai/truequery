-- Completion rate (integer division truncates to 0 in SQLite).
SELECT
  SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) / COUNT(*) AS completion_rate
FROM orders;
