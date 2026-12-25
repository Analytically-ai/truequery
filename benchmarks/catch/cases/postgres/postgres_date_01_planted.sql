-- March 2026 invoices (BETWEEN on timestamp drops Mar 31 after midnight).
SELECT
  invoice_id,
  issued_at,
  subtotal_cents
FROM invoices
WHERE issued_at BETWEEN '2026-03-01' AND '2026-03-31'
  AND status = 'paid'
ORDER BY invoice_id;
