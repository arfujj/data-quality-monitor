-- Delete at least 70% of today's rows (row_count_anomaly failure)
DELETE FROM public.orders
WHERE DATE(updated_at) = CURRENT_DATE
  AND (SUBSTRING(order_id FROM 3))::int % 10 < 7;

-- Introduce nulls for >=30% of remaining rows (null_rate failure)
UPDATE public.orders
SET customer_id = NULL
WHERE DATE(updated_at) = CURRENT_DATE
  AND (SUBSTRING(order_id FROM 3))::int % 10 >= 7;

-- Duplicate order_id values (uniqueness failure)
UPDATE public.orders
SET order_id = 'o_dup'
WHERE DATE(updated_at) = CURRENT_DATE
  AND (SUBSTRING(order_id FROM 3))::int % 10 >= 8;

-- Make the dataset stale (freshness failure)
UPDATE public.orders
SET updated_at = NOW() - INTERVAL '10 days';
