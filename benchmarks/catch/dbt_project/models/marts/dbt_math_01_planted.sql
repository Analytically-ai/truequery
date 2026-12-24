-- Paid share per account (unguarded integer division in dbt).
SELECT
  account_id,
  SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END) / COUNT(*) AS paid_share
FROM {{ ref('stg_invoices') }}
GROUP BY account_id
