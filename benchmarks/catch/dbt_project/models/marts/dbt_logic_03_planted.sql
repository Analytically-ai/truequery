-- Positive paid or open invoices.
SELECT
  invoice_id,
  account_id,
  status,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE status = 'paid' OR status = 'open' AND subtotal_cents > 0
