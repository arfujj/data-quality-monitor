-- Make the dataset stale (freshness failure)
UPDATE public.orders
SET updated_at = NOW() - INTERVAL '10 days';

-- Delete at least 70% of rows (row_count_anomaly failure)
DELETE FROM public.orders
WHERE (SUBSTRING(order_id FROM 3))::int % 10 < 7;

-- Introduce nulls for >=30% of remaining rows (null_rate failure)
UPDATE public.orders
SET customer_id = NULL
WHERE (SUBSTRING(order_id FROM 3))::int % 10 < 3;

-- Duplicate order_id values (uniqueness failure)
UPDATE public.orders
SET order_id = 'o_dup'
WHERE (SUBSTRING(order_id FROM 3))::int % 5 = 0;
