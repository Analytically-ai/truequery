-- Paid revenue per account using ref() and a CTE.
WITH paid_invoices AS (
  SELECT
    invoice_id,
    account_id,
    subtotal_cents
  FROM {{ ref('stg_invoices') }}
  WHERE status = 'paid'
)
SELECT
  a.account_id,
  a.account_name,
  SUM(p.subtotal_cents) AS paid_cents
FROM {{ ref('stg_accounts') }} AS a
JOIN paid_invoices AS p ON p.account_id = a.account_id
WHERE a.is_sandbox = FALSE
GROUP BY a.account_id, a.account_name
