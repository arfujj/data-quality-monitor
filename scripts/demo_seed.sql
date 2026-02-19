DROP TABLE IF EXISTS public.orders;

CREATE TABLE public.orders (
  order_id TEXT,
  customer_id TEXT,
  updated_at TIMESTAMP NOT NULL
);

-- Seed 140 rows spread across the last 7 days to build a stable baseline
INSERT INTO public.orders (order_id, customer_id, updated_at)
SELECT
  'o_' || LPAD(g::text, 4, '0'),
  'c_' || LPAD(g::text, 4, '0'),
  NOW() - ((g % 7) * INTERVAL '1 day') - ((g % 24) * INTERVAL '1 hour')
FROM generate_series(1, 140) AS g;

-- Ensure freshness passes by setting today's rows to a recent timestamp
UPDATE public.orders
SET updated_at = NOW() - INTERVAL '5 minutes'
WHERE DATE(updated_at) = CURRENT_DATE;
