-- What is the average discount percent across paying subscriptions of real customers?
SELECT COUNT(*) AS paying_subscriptions,
       ROUND(AVG(COALESCE(s.discount_pct, 0)), 2) AS avg_discount_pct
FROM subscriptions s
JOIN accounts a ON a.account_id = s.account_id
WHERE s.status IN ('active', 'past_due')
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com');
