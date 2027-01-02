-- Non-sandbox invoices for accounts not on the outreach suppression list.
SELECT
  i.invoice_id,
  i.account_id,
  i.subtotal_cents
FROM {{ ref('stg_invoices') }} AS i
JOIN {{ ref('stg_accounts') }} AS a ON a.account_id = i.account_id
WHERE a.is_sandbox = FALSE
  AND i.account_id NOT IN (
    SELECT account_id
    FROM {{ ref('stg_suppressed_accounts') }}
    WHERE account_id IS NOT NULL
  )
