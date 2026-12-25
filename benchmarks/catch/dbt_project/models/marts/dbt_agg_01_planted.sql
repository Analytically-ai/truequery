-- Top 10 recent invoices.
SELECT
  invoice_id,
  account_id,
  issued_at,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE status = 'paid'
LIMIT 10
