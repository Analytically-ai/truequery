-- Top 10 recent paid non-sandbox invoices.
SELECT
  i.invoice_id,
  i.account_id,
  i.issued_at,
  i.subtotal_cents
FROM {{ ref('stg_invoices') }} AS i
JOIN {{ ref('stg_accounts') }} AS a ON a.account_id = i.account_id
WHERE a.is_sandbox = FALSE
  AND i.status = 'paid'
LIMIT 10
