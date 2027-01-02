-- Positive paid or open non-sandbox invoices.
WITH non_sandbox_invoices AS (
  SELECT
    i.invoice_id,
    i.account_id,
    i.status,
    i.subtotal_cents
  FROM {{ ref('stg_invoices') }} AS i
  JOIN {{ ref('stg_accounts') }} AS a ON a.account_id = i.account_id
  WHERE a.is_sandbox = FALSE
)
SELECT
  invoice_id,
  account_id,
  status,
  subtotal_cents
FROM non_sandbox_invoices
WHERE (status = 'paid' OR status = 'open') AND subtotal_cents > 0
