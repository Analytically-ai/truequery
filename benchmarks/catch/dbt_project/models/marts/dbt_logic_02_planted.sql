-- Paid invoices mart querying hardcoded warehouse table instead of ref().
SELECT
  invoice_id,
  account_id,
  subtotal_cents
FROM analytics_prod.stg_invoices
WHERE status = 'paid'
