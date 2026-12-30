CREATE TABLE IF NOT EXISTS chains (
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

CREATE OR REPLACE FUNCTION safe_token_name(raw TEXT) RETURNS TEXT AS $$
    SELECT nullif(btrim(left(btrim(
        regexp_replace(
            regexp_replace(
                regexp_replace(
                    regexp_replace(raw, '<[^<>]*>|[\s\u0085\u00a0\u2000-\u200a\u2028\u2029\u3000]', ' ', 'g'),
                    '[\u0001-\u001f\u007f-\u009f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\U000e0000-\U000e0fff<>`{}"\\]',
                    '', 'g'
                ),
                '(https?://|www\.)\S*|0x[0-9a-f]{8,}', ' ', 'gi'
            ),
            ' +', ' ', 'g'
        )
    ), 64)), '');
$$ LANGUAGE sql IMMUTABLE;

CREATE TABLE IF NOT EXISTS tokens (
    id SERIAL PRIMARY KEY,
    chain_id BIGINT NOT NULL CHECK (chain_id > 0),
    address TEXT NOT NULL,
    symbol TEXT NOT NULL,
    decimals SMALLINT NOT NULL CHECK (decimals BETWEEN 0 AND 36),
    is_intermediate BOOLEAN NOT NULL DEFAULT false,
    listed_by TEXT[] NOT NULL DEFAULT '{}',
    added_by TEXT,
    symbol_raw TEXT NOT NULL,
    name TEXT,
    name_raw TEXT,
    is_wrapped_native BOOLEAN NOT NULL DEFAULT false,
    UNIQUE (chain_id, address),
    UNIQUE (id, chain_id),
    CONSTRAINT tokens_address_lowercase CHECK (address = lower(address)),
    CONSTRAINT tokens_symbol_safe CHECK (symbol ~ '^[A-Za-z0-9.+_$-]{1,20}$'),
    CONSTRAINT tokens_name_safe CHECK (name IS NOT DISTINCT FROM safe_token_name(name))
);

CREATE TABLE IF NOT EXISTS listed_tokens (
    chain_id BIGINT NOT NULL CHECK (chain_id > 0),
    address TEXT NOT NULL CHECK (address = lower(address)),
    source TEXT NOT NULL CHECK (source <> 'manual'),
    symbol TEXT NOT NULL,
    decimals SMALLINT NOT NULL CHECK (decimals BETWEEN 0 AND 36),
    name TEXT,
    PRIMARY KEY (chain_id, address, source),
    CONSTRAINT listed_tokens_name_safe CHECK (name IS NOT DISTINCT FROM safe_token_name(name))
);

CREATE INDEX IF NOT EXISTS listed_tokens_symbol_idx
    ON listed_tokens (chain_id, lower(symbol));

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

CREATE INDEX IF NOT EXISTS pool_tokens_token_idx ON pool_tokens (token_id);

CREATE INDEX IF NOT EXISTS tokens_intermediate_idx
    ON tokens (chain_id) WHERE is_intermediate;

CREATE UNIQUE INDEX IF NOT EXISTS tokens_wrapped_native_idx
    ON tokens (chain_id) WHERE is_wrapped_native;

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

CREATE INDEX IF NOT EXISTS tokens_chain_symbol_idx
    ON tokens (chain_id, lower(symbol) text_pattern_ops);

CREATE INDEX IF NOT EXISTS tokens_listed_symbol_idx
    ON tokens (chain_id, lower(symbol)) WHERE listed_by <> '{}';

CREATE OR REPLACE FUNCTION safe_token_symbol(raw TEXT) RETURNS TEXT AS $$
    SELECT coalesce(
        nullif(left(regexp_replace(raw, '[^A-Za-z0-9.+_$-]', '', 'g'), 20), ''),
        'UNKNOWN'
    );
$$ LANGUAGE sql IMMUTABLE;

CREATE OR REPLACE FUNCTION tokens_normalize_symbol() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.symbol_raw := coalesce(NEW.symbol_raw, NEW.symbol);
    ELSIF NEW.symbol IS DISTINCT FROM OLD.symbol THEN
        NEW.symbol_raw := NEW.symbol;
    END IF;
    NEW.symbol := safe_token_symbol(NEW.symbol_raw);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS tokens_normalize_symbol ON tokens;

CREATE TRIGGER tokens_normalize_symbol BEFORE INSERT OR UPDATE OF symbol ON tokens
    FOR EACH ROW EXECUTE FUNCTION tokens_normalize_symbol();

CREATE OR REPLACE FUNCTION tokens_normalize_name() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.name_raw := coalesce(NEW.name_raw, NEW.name);
    ELSIF NEW.name IS DISTINCT FROM OLD.name THEN
        NEW.name_raw := NEW.name;
    END IF;
    NEW.name := safe_token_name(NEW.name_raw);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Runs after tokens_fill_listing, which can take the name from a list: the order is by name
DROP TRIGGER IF EXISTS tokens_normalize_name ON tokens;

CREATE TRIGGER tokens_normalize_name BEFORE INSERT OR UPDATE OF name ON tokens
    FOR EACH ROW EXECUTE FUNCTION tokens_normalize_name();

CREATE OR REPLACE FUNCTION tokens_fill_listing() RETURNS trigger AS $$
BEGIN
    NEW.listed_by := NEW.listed_by || ARRAY(
        SELECT l.source FROM listed_tokens l
        WHERE l.chain_id = NEW.chain_id
          AND l.address = NEW.address
          AND l.decimals = NEW.decimals
          AND l.source <> ALL (NEW.listed_by)
        ORDER BY l.source
    );
    IF NEW.name IS NULL THEN
        SELECT l.name INTO NEW.name FROM listed_tokens l
        WHERE l.chain_id = NEW.chain_id
          AND l.address = NEW.address
          AND l.decimals = NEW.decimals
          AND l.name IS NOT NULL
        ORDER BY l.source
        LIMIT 1;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS tokens_fill_listing ON tokens;

CREATE TRIGGER tokens_fill_listing BEFORE INSERT ON tokens
    FOR EACH ROW EXECUTE FUNCTION tokens_fill_listing();

CREATE OR REPLACE VIEW token_trust AS
SELECT
    t.chain_id,
    t.address,
    t.listed_by,
    t.listed_by <> '{}' AS listed,
    (t.listed_by = '{}' AND (
        t.symbol_raw <> t.symbol
        OR EXISTS (
            SELECT 1 FROM tokens x
            WHERE x.chain_id = t.chain_id
              AND x.listed_by <> '{}'
              AND lower(x.symbol) = lower(t.symbol)
              AND x.address <> t.address
        )
        OR EXISTS (
            SELECT 1 FROM listed_tokens l
            WHERE l.chain_id = t.chain_id
              AND lower(l.symbol) = lower(t.symbol)
              AND l.address <> t.address
        )
    )) AS suspicious
FROM tokens t;
