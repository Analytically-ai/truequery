-- Non-sandbox accounts with no invoices.
SELECT
  a.account_id,
  a.account_name
FROM {{ ref('stg_accounts') }} AS a
LEFT JOIN {{ ref('stg_invoices') }} AS i ON i.account_id = a.account_id
WHERE a.is_sandbox = FALSE
  AND i.invoice_id IS NULL
