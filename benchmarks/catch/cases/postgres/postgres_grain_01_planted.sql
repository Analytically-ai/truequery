-- Current plan per account (missing is_current = TRUE filter).
SELECT
  a.account_id,
  a.account_name,
  p.plan_name
FROM accounts AS a
JOIN account_plans AS p ON p.account_id = a.account_id
WHERE a.is_sandbox = FALSE
ORDER BY a.account_id;
