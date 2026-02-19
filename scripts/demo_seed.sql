DROP TABLE IF EXISTS public.orders;

CREATE TABLE public.orders (
  order_id TEXT PRIMARY KEY,
  customer_id TEXT,
  updated_at TIMESTAMP NOT NULL
);

INSERT INTO public.orders (order_id, customer_id, updated_at) VALUES
  ('o_1001', 'c_001', NOW() - INTERVAL '5 minutes'),
  ('o_1002', 'c_002', NOW() - INTERVAL '10 minutes'),
  ('o_1003', 'c_003', NOW() - INTERVAL '30 minutes'),
  ('o_1004', 'c_004', NOW() - INTERVAL '45 minutes'),
  ('o_1005', 'c_005', NOW() - INTERVAL '50 minutes');

-- Backfill last 7 days to establish a baseline
INSERT INTO public.orders (order_id, customer_id, updated_at)
SELECT
  'o_hist_' || g::text,
  'c_hist_' || g::text,
  (NOW() - (g % 7) * INTERVAL '1 day')
FROM generate_series(1, 50) AS g;
