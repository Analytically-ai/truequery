-- Paid invoice revenue and seats per account (lines rolled up per invoice).
WITH seats_per_invoice AS (
  SELECT invoice_id, SUM(seats) AS seats
  FROM invoice_lines
  GROUP BY invoice_id
)
SELECT
  i.account_id,
  SUM(i.subtotal_cents) AS paid_cents,
  SUM(s.seats) AS total_seats
FROM invoices AS i
JOIN seats_per_invoice AS s ON s.invoice_id = i.invoice_id
WHERE i.status = 'paid'
GROUP BY i.account_id
ORDER BY i.account_id;
