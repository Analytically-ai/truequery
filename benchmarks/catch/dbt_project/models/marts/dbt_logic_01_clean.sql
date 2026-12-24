-- Paid invoices mart with explicit columns.
SELECT
  invoice_id,
  account_id,
  invoice_date,
  issued_at,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE status = 'paid'
