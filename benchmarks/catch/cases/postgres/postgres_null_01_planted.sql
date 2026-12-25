-- Accounts without a legacy code (= NULL bug).
SELECT
  account_id,
  account_name
FROM accounts
WHERE legacy_code = NULL
ORDER BY account_id;
