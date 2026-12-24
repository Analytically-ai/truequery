-- Enterprise accounts (wrong casing 'Enterprise').
SELECT
  account_id,
  account_name
FROM accounts
WHERE segment = 'Enterprise' AND is_sandbox = FALSE
ORDER BY account_id;
