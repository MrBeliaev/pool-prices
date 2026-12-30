-- Base (8453). All addresses lowercase.

INSERT INTO chains (chain_id, name, type) VALUES
    (8453, 'Base', 'evm')
ON CONFLICT (chain_id) DO NOTHING;

INSERT INTO dexes (name, protocol, chain_id, factory_address, quoter_address, fee) VALUES
    ('Uniswap V2', 'uniswap_v2', 8453, '0x8909dc15e40173ff4699343b6eb8132c65e18ec6', NULL, 3000),
    ('Uniswap V3', 'uniswap_v3', 8453, '0x33128a8fc17869897dce68ed026d694621f6fdfd', '0x3d4e44eb1374240ce5f1b871ab261cd16335b76a', NULL),
    ('Uniswap V4', 'uniswap_v4', 8453, '0x498581ff718922c3f8e6a244956af099b2652b2b', '0xe1a6c5803e3c44368b171bd680c7d32dfc92ca47', NULL)
ON CONFLICT (chain_id, factory_address) DO NOTHING;

INSERT INTO tokens (chain_id, address, symbol, decimals, is_intermediate, is_wrapped_native, name) VALUES
    (8453, '0x4200000000000000000000000000000000000006', 'WETH', 18, true, true, 'Wrapped Ether'),
    (8453, '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913', 'USDC', 6,  true, false, 'USD Coin')
ON CONFLICT (chain_id, address) DO UPDATE SET
    is_intermediate = EXCLUDED.is_intermediate,
    is_wrapped_native = EXCLUDED.is_wrapped_native,
    name = coalesce(tokens.name, EXCLUDED.name);

INSERT INTO pools (dex_id, address, fee)
SELECT d.id, v.address, v.fee
FROM (VALUES
    ('0x8909dc15e40173ff4699343b6eb8132c65e18ec6', '0x88a43bbdf9d098eec7bceda4e2494615dfd9bb9c', NULL::int),
    ('0x33128a8fc17869897dce68ed026d694621f6fdfd', '0xd0b53d9277642d899df5c87a3966a349a798f224', 500)
) AS v(factory, address, fee)
JOIN dexes d ON d.chain_id = 8453 AND d.factory_address = v.factory
ON CONFLICT (dex_id, address) DO NOTHING;

INSERT INTO pool_tokens (pool_id, token_id, position)
SELECT p.id, t.id, v.position
FROM (VALUES
    ('0x88a43bbdf9d098eec7bceda4e2494615dfd9bb9c', '0x4200000000000000000000000000000000000006', 0),
    ('0x88a43bbdf9d098eec7bceda4e2494615dfd9bb9c', '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913', 1),
    ('0xd0b53d9277642d899df5c87a3966a349a798f224', '0x4200000000000000000000000000000000000006', 0),
    ('0xd0b53d9277642d899df5c87a3966a349a798f224', '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913', 1)
) AS v(pool, token, position)
JOIN pools p  ON p.chain_id = 8453 AND p.address = v.pool
JOIN tokens t ON t.chain_id = 8453 AND t.address = v.token
ON CONFLICT DO NOTHING;

UPDATE tokens SET listed_by = array_append(listed_by, 'manual')
WHERE chain_id = 8453
  AND address IN (
    '0x4200000000000000000000000000000000000006',  -- WETH
    '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913'   -- USDC
  )
  AND NOT ('manual' = ANY(listed_by));
