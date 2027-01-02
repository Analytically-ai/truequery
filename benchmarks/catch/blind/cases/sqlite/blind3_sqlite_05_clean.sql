-- Which paying subscriptions of real customers had no invoice issued in June 2024?
SELECT s.subscription_id, a.account_name, s.plan_id
FROM subscriptions s
JOIN accounts a ON a.account_id = s.account_id
WHERE s.status IN ('active', 'past_due')
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com')
  AND s.subscription_id NOT IN (
        SELECT i.subscription_id
        FROM invoices i
        WHERE i.issued_at >= '2024-06-01' AND i.issued_at < '2024-07-01'
          AND i.subscription_id IS NOT NULL)
ORDER BY s.subscription_id;
