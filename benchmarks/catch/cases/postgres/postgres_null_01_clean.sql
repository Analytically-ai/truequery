-- Accounts without a legacy code.
SELECT
  account_id,
  account_name
FROM accounts
WHERE is_sandbox = FALSE
  AND legacy_code IS NULL
ORDER BY account_id;
