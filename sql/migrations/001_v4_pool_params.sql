-- Active: 1761581485264@@127.0.0.1@5432@pool_prices
ALTER TABLE pools ADD COLUMN IF NOT EXISTS tick_spacing INTEGER;
ALTER TABLE pools ADD COLUMN IF NOT EXISTS hooks TEXT;

ALTER TABLE pools DROP CONSTRAINT IF EXISTS pools_v4_params_check;
ALTER TABLE pools ADD CONSTRAINT pools_v4_params_check
    CHECK ((length(address) = 66) = (tick_spacing IS NOT NULL AND hooks IS NOT NULL));
ALTER TABLE pools DROP CONSTRAINT IF EXISTS pools_v4_params_pair_check;
ALTER TABLE pools ADD CONSTRAINT pools_v4_params_pair_check
    CHECK ((tick_spacing IS NULL) = (hooks IS NULL));
