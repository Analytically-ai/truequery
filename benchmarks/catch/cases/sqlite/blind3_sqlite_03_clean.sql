-- What was net collected revenue in USD per month in Q2 2024 from real customers?
SELECT strftime('%Y-%m', pay.attempted_at) AS month,
       ROUND(SUM(CASE pay.kind WHEN 'refund' THEN -pay.amount_cents ELSE pay.amount_cents END
                 * COALESCE(fx.usd_per_unit, 1.0)) / 100.0, 2) AS net_collected_usd
FROM payments pay
JOIN invoices i ON i.invoice_id = pay.invoice_id
JOIN accounts a ON a.account_id = i.account_id
LEFT JOIN fx_rates fx
       ON fx.currency = i.currency
      AND fx.month = strftime('%Y-%m', pay.attempted_at)
WHERE pay.status = 'succeeded'
  AND pay.attempted_at >= '2024-04-01' AND pay.attempted_at < '2024-07-01'
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com')
GROUP BY 1
ORDER BY 1;
