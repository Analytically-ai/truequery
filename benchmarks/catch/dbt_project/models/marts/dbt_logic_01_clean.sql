-- Invoice count per non-sandbox account, including accounts with zero invoices.
SELECT
  a.account_id,
  a.account_name,
  COUNT(i.invoice_id) AS invoice_count
FROM {{ ref('stg_accounts') }} AS a
LEFT JOIN {{ ref('stg_invoices') }} AS i ON i.account_id = a.account_id
WHERE a.is_sandbox = FALSE
GROUP BY a.account_id, a.account_name
