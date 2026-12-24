-- Invoices for accounts outside sandbox accounts (NULL-safe NOT IN in dbt).
SELECT
  invoice_id,
  account_id,
  subtotal_cents
FROM {{ ref('stg_invoices') }}
WHERE account_id NOT IN (
  SELECT account_id
  FROM {{ ref('stg_accounts') }}
  WHERE is_sandbox = TRUE AND account_id IS NOT NULL
)
