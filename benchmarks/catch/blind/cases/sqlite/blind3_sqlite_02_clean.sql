-- What is current ARR in USD per customer country for real (non-test) customers?
SELECT a.country,
       ROUND(12 * SUM(CASE p.billing_interval WHEN 'year' THEN p.price_cents / 12.0 ELSE p.price_cents END
                      * s.seats * (1 - COALESCE(s.discount_pct, 0) / 100.0)) / 100.0, 2) AS arr_usd
FROM subscriptions s
JOIN plans p ON p.plan_id = s.plan_id
JOIN accounts a ON a.account_id = s.account_id
WHERE s.status IN ('active', 'past_due')
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com')
GROUP BY a.country
ORDER BY a.country;
