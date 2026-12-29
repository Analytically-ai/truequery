-- Paid invoice share.
SELECT
  (COUNT(*) FILTER (WHERE i.status = 'paid'))::numeric
    / NULLIF(COUNT(*), 0) AS paid_share
FROM invoices AS i
JOIN accounts AS a ON a.account_id = i.account_id
WHERE a.is_sandbox = FALSE;
