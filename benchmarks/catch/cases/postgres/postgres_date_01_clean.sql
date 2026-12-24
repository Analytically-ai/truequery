-- March 2026 invoices using half-open timestamp bounds.
SELECT
  invoice_id,
  issued_at,
  subtotal_cents
FROM invoices
WHERE issued_at >= TIMESTAMP '2026-03-01 00:00:00'
  AND issued_at < TIMESTAMP '2026-04-01 00:00:00'
  AND status = 'paid'
ORDER BY invoice_id;
