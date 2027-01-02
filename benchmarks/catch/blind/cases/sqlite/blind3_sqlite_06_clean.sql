-- How many new real-customer accounts signed up in March 2024?
SELECT COUNT(*) AS new_signups
FROM accounts a
WHERE date(a.created_at) BETWEEN '2024-03-01' AND '2024-03-31'
  AND COALESCE(a.is_test, 0) = 0
  AND lower(a.email_domain) NOT IN ('cloudnote.io', 'example.com');
