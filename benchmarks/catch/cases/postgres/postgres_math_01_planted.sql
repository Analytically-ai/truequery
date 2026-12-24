-- Paid invoice share (integer division truncates 4 / 6 to 0 in Postgres).
SELECT
  COUNT(*) FILTER (WHERE status = 'paid') / COUNT(*) AS paid_share
FROM invoices;
