-- Paid invoice share.
SELECT
  COUNT(*) FILTER (WHERE status = 'paid') / COUNT(*) AS paid_share
FROM invoices;
