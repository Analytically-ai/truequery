-- Positive paid or open invoices (missing parentheses around OR in dbt).
SELECT
  invoice_id,
  account_id,
  status,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE status = 'paid' OR status = 'open' AND subtotal_cents > 0
