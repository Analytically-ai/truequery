-- March invoices dbt model (BETWEEN on issued_at timestamp drops Mar 31).
SELECT
  invoice_id,
  account_id,
  issued_at,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE issued_at BETWEEN '2026-03-01' AND '2026-03-31'
