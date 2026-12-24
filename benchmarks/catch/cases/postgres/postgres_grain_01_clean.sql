-- Latest plan per account using Postgres DISTINCT ON.
SELECT DISTINCT ON (a.account_id)
  a.account_id,
  a.account_name,
  p.plan_name
FROM accounts AS a
JOIN account_plans AS p ON p.account_id = a.account_id
WHERE a.is_sandbox = FALSE
ORDER BY a.account_id, p.effective_date DESC, p.plan_row_id DESC;
