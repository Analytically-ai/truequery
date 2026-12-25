-- Invoices for accounts not on the outreach suppression list.
SELECT
  invoice_id,
  account_id,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE account_id NOT IN (
  SELECT account_id
  FROM {{ ref('stg_suppressed_accounts') }}
  WHERE account_id IS NOT NULL
)
