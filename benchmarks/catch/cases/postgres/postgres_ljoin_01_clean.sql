-- Every non-sandbox invoice with its applied credit amount (0 if none).
SELECT
  i.invoice_id,
  i.subtotal_cents,
  COALESCE(c.credit_cents, 0) AS credit_cents
FROM invoices AS i
JOIN accounts AS a ON a.account_id = i.account_id
LEFT JOIN credits AS c
  ON c.invoice_id = i.invoice_id AND c.status = 'applied'
WHERE a.is_sandbox = FALSE
ORDER BY i.invoice_id;
