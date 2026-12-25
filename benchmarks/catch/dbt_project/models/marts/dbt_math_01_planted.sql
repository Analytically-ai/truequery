-- Paid invoice share per account.
SELECT
  account_id,
  SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END) / COUNT(*) AS paid_share
FROM {{ ref('stg_invoices') }}
GROUP BY account_id
