ALTER TABLE tokens
    ADD COLUMN IF NOT EXISTS is_intermediate BOOLEAN NOT NULL DEFAULT false;

CREATE INDEX IF NOT EXISTS tokens_intermediate_idx
    ON tokens (chain_id) WHERE is_intermediate;

UPDATE tokens SET is_intermediate = true
WHERE chain_id = 1 AND address IN (
    '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2',  -- WETH
    '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48',  -- USDC
    '0x6b175474e89094c44da98b954eedeac495271d0f'   -- DAI
);
