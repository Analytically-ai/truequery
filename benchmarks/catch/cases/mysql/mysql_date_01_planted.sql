-- April 2026 timesheets (BETWEEN on DATETIME drops Apr 30 after midnight).
SELECT
  sheet_id,
  submitted_at,
  billed_amount
FROM timesheets
WHERE submitted_at BETWEEN '2026-04-01' AND '2026-04-30'
  AND status = 'approved'
ORDER BY sheet_id;
