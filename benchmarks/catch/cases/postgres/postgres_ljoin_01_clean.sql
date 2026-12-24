-- Invoices with applied credits or no credit row (OR IS NULL preserves unmatched).
SELECT
  i.invoice_id,
  i.subtotal_cents,
  COALESCE(c.credit_cents, 0) AS credit_cents
FROM invoices AS i
LEFT JOIN credits AS c ON c.invoice_id = i.invoice_id
WHERE c.status = 'applied' OR c.credit_id IS NULL
ORDER BY i.invoice_id;
