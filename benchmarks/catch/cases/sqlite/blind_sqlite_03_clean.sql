-- What share of orders were completed (completion rate), across all real customers' orders?
SELECT 1.0 * SUM(CASE WHEN o.status = 'completed' THEN 1 ELSE 0 END) / COUNT(*) AS completion_rate
FROM orders o
JOIN customers c ON c.customer_id = o.customer_id
WHERE c.is_test = 0;
