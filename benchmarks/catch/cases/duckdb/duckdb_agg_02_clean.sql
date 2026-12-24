-- Combined delivered freight rows for warehouses 1 and 2 using UNION ALL.
SELECT shipment_id, freight_cost
FROM shipments
WHERE warehouse_id = 1 AND status = 'delivered'
UNION ALL
SELECT shipment_id, freight_cost
FROM shipments
WHERE warehouse_id = 2 AND status = 'delivered';
