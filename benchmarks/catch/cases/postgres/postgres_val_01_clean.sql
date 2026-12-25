-- Enterprise accounts with case-normalized comparison.
SELECT
  account_id,
  account_name
FROM accounts
WHERE LOWER(segment) = 'enterprise' AND is_sandbox = FALSE
ORDER BY account_id;
