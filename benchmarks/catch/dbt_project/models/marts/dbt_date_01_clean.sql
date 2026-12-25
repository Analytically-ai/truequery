-- March invoices dbt model using half-open timestamp bounds.
SELECT
  invoice_id,
  account_id,
  issued_at,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE issued_at >= DATE '2026-03-01'
  AND issued_at < DATE '2026-04-01'
