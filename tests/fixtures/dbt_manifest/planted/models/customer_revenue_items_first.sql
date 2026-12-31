-- The control: items are counted per order before the join.
select o.customer_id,
       sum(o.amount) as revenue,
       sum(i.items) as items
from main.orders as o
join (select order_id, count(*) as items
      from main.order_items group by order_id) as i
  on i.order_id = o.order_id
group by o.customer_id
