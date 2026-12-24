-- Customer paid billing (forgets to exclude sandbox account 4).
SELECT
  SUM(i.subtotal_cents) AS total_paid_cents
FROM invoices AS i
JOIN accounts AS a ON a.account_id = i.account_id
WHERE i.status = 'paid';
