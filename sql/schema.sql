CREATE TABLE IF NOT EXISTS dexes (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    protocol TEXT NOT NULL CHECK (
        protocol IN (
            'uniswap_v2',
            'uniswap_v3',
            'uniswap_v4'
        )
    ),
    chain_id BIGINT NOT NULL CHECK (chain_id > 0),
    factory_address TEXT NOT NULL,
    quoter_address TEXT,
    fee INTEGER CHECK (
        fee >= 0
        AND fee < 1000000
    ),
    UNIQUE (chain_id, factory_address),
    CHECK ((protocol = 'uniswap_v2') = (fee IS NOT NULL)),
    UNIQUE (id, chain_id),
    CONSTRAINT dexes_addresses_lowercase
    CHECK (factory_address = lower(factory_address) AND quoter_address = lower(quoter_address))
);

CREATE TABLE IF NOT EXISTS tokens (
    id SERIAL PRIMARY KEY,
    chain_id BIGINT NOT NULL CHECK (chain_id > 0),
    address TEXT NOT NULL,
    symbol TEXT NOT NULL,
    decimals SMALLINT NOT NULL CHECK (decimals BETWEEN 0 AND 36),
    is_intermediate BOOLEAN NOT NULL DEFAULT false,
    UNIQUE (chain_id, address),
    UNIQUE (id, chain_id),
    CONSTRAINT tokens_address_lowercase CHECK (address = lower(address))
);

CREATE TABLE IF NOT EXISTS pools (
    id SERIAL PRIMARY KEY,
    dex_id INTEGER NOT NULL,
    address TEXT NOT NULL,
    fee INTEGER NOT NULL CHECK (fee >= 0 AND fee < 1000000),
    tick_spacing INTEGER,
    hooks TEXT,
    chain_id BIGINT NOT NULL,
    UNIQUE (dex_id, address),
    UNIQUE (id, chain_id),
    FOREIGN KEY (dex_id, chain_id) REFERENCES dexes (id, chain_id),
    CONSTRAINT pools_v4_params CHECK (
        (length(address) = 66 AND tick_spacing IS NOT NULL AND hooks IS NOT NULL)
        OR (length(address) = 42 AND tick_spacing IS NULL AND hooks IS NULL)
    ),
    CONSTRAINT pools_addresses_lowercase CHECK (address = lower(address) AND hooks = lower(hooks))
);

CREATE OR REPLACE FUNCTION pools_fill_fee() RETURNS trigger AS $$
BEGIN
    IF NEW.fee IS NULL THEN
        SELECT fee INTO NEW.fee FROM dexes WHERE id = NEW.dex_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS pools_fill_fee ON pools;

CREATE TRIGGER pools_fill_fee BEFORE INSERT ON pools
    FOR EACH ROW EXECUTE FUNCTION pools_fill_fee();

CREATE TABLE IF NOT EXISTS pool_tokens (
    pool_id INTEGER NOT NULL,
    token_id INTEGER NOT NULL,
    position SMALLINT NOT NULL CHECK (position >= 0),
    chain_id BIGINT NOT NULL,
    PRIMARY KEY (pool_id, token_id),
    UNIQUE (pool_id, position),
    FOREIGN KEY (pool_id, chain_id) REFERENCES pools (id, chain_id) ON DELETE CASCADE,
    FOREIGN KEY (token_id, chain_id) REFERENCES tokens (id, chain_id)
);

CREATE INDEX IF NOT EXISTS tokens_intermediate_idx
    ON tokens (chain_id) WHERE is_intermediate;

CREATE OR REPLACE FUNCTION pools_fill_chain() RETURNS trigger AS $$
BEGIN
    IF NEW.chain_id IS NULL THEN
        SELECT chain_id INTO NEW.chain_id FROM dexes WHERE id = NEW.dex_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS pools_fill_chain ON pools;

CREATE TRIGGER pools_fill_chain BEFORE INSERT ON pools
    FOR EACH ROW EXECUTE FUNCTION pools_fill_chain();

CREATE OR REPLACE FUNCTION pool_tokens_fill_chain() RETURNS trigger AS $$
BEGIN
    IF NEW.chain_id IS NULL THEN
        SELECT chain_id INTO NEW.chain_id FROM pools WHERE id = NEW.pool_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS pool_tokens_fill_chain ON pool_tokens;

CREATE TRIGGER pool_tokens_fill_chain BEFORE INSERT ON pool_tokens
    FOR EACH ROW EXECUTE FUNCTION pool_tokens_fill_chain();
