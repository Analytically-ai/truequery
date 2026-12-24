-- Planted: orders repeat once per item after the join, so revenue is too big.
select o.customer_id,
       sum(o.amount) as revenue,
       count(i.item_id) as items
from main.orders as o
join main.order_items as i on i.order_id = o.order_id
group by o.customer_id
