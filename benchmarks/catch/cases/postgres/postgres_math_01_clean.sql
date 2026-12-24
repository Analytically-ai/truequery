-- Paid invoice share with numeric cast and NULLIF guard.
SELECT
  (COUNT(*) FILTER (WHERE status = 'paid'))::numeric
    / NULLIF(COUNT(*), 0) AS paid_share
FROM invoices;
