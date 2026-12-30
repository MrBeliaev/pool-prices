-- Ethereum mainnet (1). All addresses lowercase.

INSERT INTO chains (chain_id, name, type) VALUES
    (1, 'Ethereum', 'evm')
ON CONFLICT (chain_id) DO NOTHING;

INSERT INTO dexes (name, protocol, chain_id, factory_address, quoter_address, fee) VALUES
    ('Uniswap V2', 'uniswap_v2', 1, '0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f', NULL, 3000),
    ('SushiSwap V2', 'uniswap_v2', 1, '0xc0aee478e3658e2610c5f7a4a2e1777ce9e4f2ac', NULL, 3000),
    ('Uniswap V3', 'uniswap_v3', 1, '0x1f98431c8ad98523631ae4a59f267346ea31f984', '0x61ffe014ba17989e743c5f6cb21bf9697530b21e', NULL),
    ('Uniswap V4', 'uniswap_v4', 1, '0x000000000004444c5dc75cb358380d2e3de08a90', '0x52f0e24d1c21c8a0cb1e5a5dd6198556bd9e1203', NULL)
ON CONFLICT (chain_id, factory_address) DO NOTHING;

INSERT INTO tokens (chain_id, address, symbol, decimals, is_intermediate, is_wrapped_native, name) VALUES
    (1, '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 'WETH', 18, true, true, 'Wrapped Ether'),
    (1, '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 'USDC', 6, true, false, 'USD Coin'),
    (1, '0xdac17f958d2ee523a2206206994597c13d831ec7', 'USDT', 6, true, false, 'Tether USD'),
    (1, '0x6b175474e89094c44da98b954eedeac495271d0f', 'DAI', 18, true, false, 'Dai Stablecoin'),
    (1, '0x2260fac5e5542a773aa44fbcfedf7c193bc2c599', 'WBTC', 8, true, false, 'Wrapped BTC')
ON CONFLICT (chain_id, address) DO UPDATE SET
    is_intermediate = EXCLUDED.is_intermediate,
    is_wrapped_native = EXCLUDED.is_wrapped_native,
    name = coalesce(tokens.name, EXCLUDED.name);

INSERT INTO pools (dex_id, address, fee)
SELECT d.id, v.address, v.fee
FROM (VALUES
    ('0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f', '0xae461ca67b15dc8dc81ce7615e0320da1a9ab8d5', 3000),  -- Uniswap V2
    ('0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f', '0xbb2b8038a1640196fbe3e38816f3e67cba72d940', 3000),  -- Uniswap V2
    ('0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f', '0xa478c2975ab1ea89e8196811f51a7b7ade33eb11', 3000),  -- Uniswap V2
    ('0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f', '0x0d4a11d5eeaac28ec3f61d100daf4d40471f1852', 3000),  -- Uniswap V2
    ('0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f', '0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc', 3000),  -- Uniswap V2
    ('0xc0aee478e3658e2610c5f7a4a2e1777ce9e4f2ac', '0xc3d03e4f041fd4cd388c549ee2a29a9e5075882f', 3000),  -- SushiSwap V2
    ('0xc0aee478e3658e2610c5f7a4a2e1777ce9e4f2ac', '0x06da0fd433c1a5d7a4faa01111c044910a184553', 3000),  -- SushiSwap V2
    ('0xc0aee478e3658e2610c5f7a4a2e1777ce9e4f2ac', '0x397ff1542f962076d0bfe58ea045ffa2d347aca0', 3000),  -- SushiSwap V2
    ('0x1f98431c8ad98523631ae4a59f267346ea31f984', '0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640', 500),  -- Uniswap V3
    ('0x1f98431c8ad98523631ae4a59f267346ea31f984', '0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8', 3000),  -- Uniswap V3
    ('0x1f98431c8ad98523631ae4a59f267346ea31f984', '0x4e68ccd3e89f51c3074ca5072bbac773960dfa36', 3000),  -- Uniswap V3
    ('0x1f98431c8ad98523631ae4a59f267346ea31f984', '0x3416cf6c708da44db2624d63ea0aaef7113527c6', 100)  -- Uniswap V3
) AS v(factory, address, fee)
JOIN dexes d ON d.chain_id = 1 AND d.factory_address = v.factory
ON CONFLICT (dex_id, address) DO NOTHING;

INSERT INTO pool_tokens (pool_id, token_id, position)
SELECT p.id, t.id, v.position
FROM (VALUES
    ('0xae461ca67b15dc8dc81ce7615e0320da1a9ab8d5', '0x6b175474e89094c44da98b954eedeac495271d0f', 0),  -- DAI
    ('0xae461ca67b15dc8dc81ce7615e0320da1a9ab8d5', '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 1),  -- USDC
    ('0xbb2b8038a1640196fbe3e38816f3e67cba72d940', '0x2260fac5e5542a773aa44fbcfedf7c193bc2c599', 0),  -- WBTC
    ('0xbb2b8038a1640196fbe3e38816f3e67cba72d940', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 1),  -- WETH
    ('0xa478c2975ab1ea89e8196811f51a7b7ade33eb11', '0x6b175474e89094c44da98b954eedeac495271d0f', 0),  -- DAI
    ('0xa478c2975ab1ea89e8196811f51a7b7ade33eb11', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 1),  -- WETH
    ('0x0d4a11d5eeaac28ec3f61d100daf4d40471f1852', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 0),  -- WETH
    ('0x0d4a11d5eeaac28ec3f61d100daf4d40471f1852', '0xdac17f958d2ee523a2206206994597c13d831ec7', 1),  -- USDT
    ('0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc', '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 0),  -- USDC
    ('0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 1),  -- WETH
    ('0xc3d03e4f041fd4cd388c549ee2a29a9e5075882f', '0x6b175474e89094c44da98b954eedeac495271d0f', 0),  -- DAI
    ('0xc3d03e4f041fd4cd388c549ee2a29a9e5075882f', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 1),  -- WETH
    ('0x06da0fd433c1a5d7a4faa01111c044910a184553', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 0),  -- WETH
    ('0x06da0fd433c1a5d7a4faa01111c044910a184553', '0xdac17f958d2ee523a2206206994597c13d831ec7', 1),  -- USDT
    ('0x397ff1542f962076d0bfe58ea045ffa2d347aca0', '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 0),  -- USDC
    ('0x397ff1542f962076d0bfe58ea045ffa2d347aca0', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 1),  -- WETH
    ('0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640', '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 0),  -- USDC
    ('0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 1),  -- WETH
    ('0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8', '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 0),  -- USDC
    ('0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 1),  -- WETH
    ('0x4e68ccd3e89f51c3074ca5072bbac773960dfa36', '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 0),  -- WETH
    ('0x4e68ccd3e89f51c3074ca5072bbac773960dfa36', '0xdac17f958d2ee523a2206206994597c13d831ec7', 1),  -- USDT
    ('0x3416cf6c708da44db2624d63ea0aaef7113527c6', '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 0),  -- USDC
    ('0x3416cf6c708da44db2624d63ea0aaef7113527c6', '0xdac17f958d2ee523a2206206994597c13d831ec7', 1)  -- USDT
) AS v(pool, token, position)
JOIN pools p  ON p.chain_id = 1 AND p.address = v.pool
JOIN tokens t ON t.chain_id = 1 AND t.address = v.token
ON CONFLICT DO NOTHING;

UPDATE tokens SET listed_by = array_append(listed_by, 'manual')
WHERE chain_id = 1
  AND address IN (
    '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2',  -- WETH
    '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48',  -- USDC
    '0xdac17f958d2ee523a2206206994597c13d831ec7',  -- USDT
    '0x6b175474e89094c44da98b954eedeac495271d0f',  -- DAI
    '0x2260fac5e5542a773aa44fbcfedf7c193bc2c599'   -- WBTC
  )
  AND NOT ('manual' = ANY(listed_by));
