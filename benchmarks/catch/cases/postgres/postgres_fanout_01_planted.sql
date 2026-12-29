-- Paid invoice revenue and seats per account.
SELECT
  i.account_id,
  SUM(i.subtotal_cents) AS paid_cents,
  SUM(l.seats) AS total_seats
FROM invoices AS i
JOIN accounts AS a ON a.account_id = i.account_id
JOIN invoice_lines AS l ON l.invoice_id = i.invoice_id
WHERE a.is_sandbox = FALSE
  AND i.status = 'paid'
GROUP BY i.account_id
ORDER BY i.account_id;
