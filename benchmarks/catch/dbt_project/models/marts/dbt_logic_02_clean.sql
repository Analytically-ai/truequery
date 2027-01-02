-- Paid non-sandbox invoice size buckets (small < 10000, standard 10000..49999, large >= 50000).
SELECT
  i.invoice_id,
  i.subtotal_cents,
  CASE
    WHEN i.subtotal_cents >= 50000 THEN 'large'
    WHEN i.subtotal_cents >= 10000 THEN 'standard'
    ELSE 'small'
  END AS size_bucket
FROM {{ ref('stg_invoices') }} AS i
JOIN {{ ref('stg_accounts') }} AS a ON a.account_id = i.account_id
WHERE a.is_sandbox = FALSE
  AND i.status = 'paid'
