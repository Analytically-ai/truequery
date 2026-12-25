-- Every account, with its paid invoices.
SELECT
  a.account_id,
  a.account_name,
  i.invoice_id
FROM {{ ref('stg_accounts') }} AS a
LEFT JOIN {{ ref('stg_invoices') }} AS i ON i.account_id = a.account_id
WHERE i.status = 'paid'
