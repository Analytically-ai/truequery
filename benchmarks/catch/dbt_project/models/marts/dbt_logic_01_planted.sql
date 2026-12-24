-- Paid invoices mart (SELECT * leaks upstream schema drift).
SELECT *
FROM {{ ref('stg_invoices') }}
WHERE status = 'paid'
