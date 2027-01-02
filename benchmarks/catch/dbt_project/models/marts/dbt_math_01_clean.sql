-- Paid invoice share per non-sandbox account.
SELECT
  i.account_id,
  CAST(SUM(CASE WHEN i.status = 'paid' THEN 1 ELSE 0 END) AS DOUBLE PRECISION)
    / NULLIF(COUNT(*), 0) AS paid_share
FROM {{ ref('stg_invoices') }} AS i
JOIN {{ ref('stg_accounts') }} AS a ON a.account_id = i.account_id
WHERE a.is_sandbox = FALSE
GROUP BY i.account_id
