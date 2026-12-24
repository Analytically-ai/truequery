-- Customer paid billing excluding sandbox accounts.
SELECT
  SUM(i.subtotal_cents) AS total_paid_cents
FROM invoices AS i
JOIN accounts AS a ON a.account_id = i.account_id
WHERE a.is_sandbox = FALSE AND i.status = 'paid';
