-- What was the charge success rate (percent of charge attempts that succeeded) by payment method in Q2 2024 for real customers?
SELECT pay.method,
       COUNT(*) AS charge_attempts,
       ROUND(SUM(CASE WHEN pay.status = 'succeeded' THEN 1 ELSE 0 END) / COUNT(*) * 100, 2) AS success_rate_pct
FROM payments pay
JOIN invoices i ON i.invoice_id = pay.invoice_id
JOIN accounts a ON a.account_id = i.account_id
WHERE pay.kind = 'charge'
  AND pay.attempted_at >= '2024-04-01' AND pay.attempted_at < '2024-07-01'
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com')
GROUP BY pay.method
ORDER BY pay.method;
