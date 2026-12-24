-- Accounts without a legacy code (proper IS NULL check).
SELECT
  account_id,
  account_name
FROM accounts
WHERE legacy_code IS NULL
ORDER BY account_id;
