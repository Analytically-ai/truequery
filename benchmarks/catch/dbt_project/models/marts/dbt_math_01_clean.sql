-- Paid share per account (float cast and NULLIF guard in dbt).
SELECT
  account_id,
  CAST(SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END) AS DOUBLE PRECISION)
    / NULLIF(COUNT(*), 0) AS paid_share
FROM {{ ref('stg_invoices') }}
GROUP BY account_id
