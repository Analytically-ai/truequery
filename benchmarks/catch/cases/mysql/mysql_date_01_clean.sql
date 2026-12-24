-- April 2026 timesheets using half-open DATETIME bounds.
SELECT
  sheet_id,
  submitted_at,
  billed_amount
FROM timesheets
WHERE submitted_at >= '2026-04-01 00:00:00'
  AND submitted_at < '2026-05-01 00:00:00'
  AND status = 'approved'
ORDER BY sheet_id;
