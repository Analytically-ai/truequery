-- Paid invoice size buckets (small < 10000, standard 10000..49999, large >= 50000).
SELECT
  invoice_id,
  subtotal_cents,
  CASE
    WHEN subtotal_cents >= 50000 THEN 'large'
    WHEN subtotal_cents >= 10000 THEN 'standard'
    ELSE 'small'
  END AS size_bucket
FROM {{ ref('stg_invoices') }}
WHERE status = 'paid'
