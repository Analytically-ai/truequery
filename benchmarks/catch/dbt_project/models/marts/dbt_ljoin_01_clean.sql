-- Accounts with no invoices.
SELECT
  a.account_id,
  a.account_name
FROM {{ ref('stg_accounts') }} AS a
LEFT JOIN {{ ref('stg_invoices') }} AS i ON i.account_id = a.account_id
WHERE i.invoice_id IS NULL
