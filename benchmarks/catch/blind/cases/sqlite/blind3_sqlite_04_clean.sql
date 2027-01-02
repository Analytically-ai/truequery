-- For each month of Q2 2024, how many real customer accounts had at least one failed charge attempt?
SELECT strftime('%Y-%m', pay.attempted_at) AS month,
       COUNT(DISTINCT i.account_id) AS accounts_with_failed_charge
FROM payments pay
JOIN invoices i ON i.invoice_id = pay.invoice_id
JOIN accounts a ON a.account_id = i.account_id
WHERE pay.kind = 'charge'
  AND pay.status = 'failed'
  AND pay.attempted_at >= '2024-04-01' AND pay.attempted_at < '2024-07-01'
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com')
GROUP BY 1
ORDER BY 1;
