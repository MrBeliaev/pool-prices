-- 1. Names and types of chains. The service quotes only on chains of type evm
CREATE TABLE chains (
    chain_id BIGINT PRIMARY KEY CHECK (chain_id > 0),
    name TEXT NOT NULL CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9 .-]{0,39}$'),
    type TEXT NOT NULL CHECK (
        type IN (
            'evm',
            'solana',
            'tron',
            'ton',
            'sui',
            'aptos',
            'starknet',
            'near',
            'cosmos'
        )
    )
);

INSERT INTO chains (chain_id, name, type) VALUES
    (1, 'Ethereum', 'evm'),
    (8453, 'Base', 'evm');

-- 2. The wrapped native token of a chain (WETH on Ethereum and Base): at most one per chain
ALTER TABLE tokens ADD COLUMN is_wrapped_native BOOLEAN NOT NULL DEFAULT false;

CREATE UNIQUE INDEX tokens_wrapped_native_idx
    ON tokens (chain_id) WHERE is_wrapped_native;

UPDATE tokens SET is_wrapped_native = true
WHERE (chain_id, address) IN (
    (1, '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2'),
    (8453, '0x4200000000000000000000000000000000000006')
);
