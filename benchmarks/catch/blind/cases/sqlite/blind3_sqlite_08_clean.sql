-- How many active users (as of 2024-06-30) does each real customer account with a paying subscription have, including accounts with none?
SELECT a.account_id, a.account_name, COUNT(u.user_id) AS active_users
FROM accounts a
LEFT JOIN users u
       ON u.account_id = a.account_id
      AND (u.deactivated_at IS NULL OR u.deactivated_at >= '2024-07-01')
      AND u.last_login_at >= '2024-06-01' AND u.last_login_at < '2024-07-01'
      AND lower(u.email) NOT LIKE '%@cloudnote.io'
WHERE COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com')
  AND EXISTS (SELECT 1 FROM subscriptions s
              WHERE s.account_id = a.account_id AND s.status IN ('active', 'past_due'))
GROUP BY a.account_id, a.account_name
ORDER BY a.account_id;
