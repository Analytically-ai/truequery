-- March 2026 paid invoices for non-sandbox accounts.
SELECT
  i.invoice_id,
  i.issued_at,
  i.subtotal_cents
FROM invoices AS i
JOIN accounts AS a ON a.account_id = i.account_id
WHERE a.is_sandbox = FALSE
  AND i.issued_at BETWEEN '2026-03-01' AND '2026-03-31'
  AND i.status = 'paid'
ORDER BY i.invoice_id;
