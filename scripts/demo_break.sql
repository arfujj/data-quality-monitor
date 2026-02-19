-- Make the dataset stale
UPDATE public.orders SET updated_at = NOW() - INTERVAL '2 hours';

-- Introduce nulls
UPDATE public.orders SET customer_id = NULL WHERE order_id IN ('o_1001', 'o_1002');

-- Duplicate order_id to reduce uniqueness (insert will fail due to PK, so drop constraint)
ALTER TABLE public.orders DROP CONSTRAINT orders_pkey;
INSERT INTO public.orders (order_id, customer_id, updated_at)
VALUES ('o_1001', 'c_dup', NOW() - INTERVAL '5 minutes');
