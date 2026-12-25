-- Top 10 recent invoices with deterministic ordering.
SELECT
  invoice_id,
  account_id,
  issued_at,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE status = 'paid'
ORDER BY issued_at DESC, invoice_id DESC
LIMIT 10
