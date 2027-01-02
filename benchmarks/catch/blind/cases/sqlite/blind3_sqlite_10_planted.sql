-- How many paying subscriptions of real customers were started in 2024, by plan tier?
SELECT p.tier, COUNT(*) AS subscriptions
FROM subscriptions s
JOIN plans p ON p.plan_id = s.plan_id
JOIN accounts a ON a.account_id = s.account_id
WHERE s.status = 'active' OR s.status = 'past_due'
  AND s.started_at >= '2024-01-01' AND s.started_at < '2025-01-01'
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com')
GROUP BY p.tier
ORDER BY p.tier;
