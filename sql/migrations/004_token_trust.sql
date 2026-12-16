-- Token lists: which lists vouch for a token, who added it, its name, and spoof-safe symbols

-- 1. New columns
ALTER TABLE tokens ADD COLUMN listed_by TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE tokens ADD COLUMN added_by TEXT;
ALTER TABLE tokens ADD COLUMN symbol_raw TEXT;
ALTER TABLE tokens ADD COLUMN name TEXT;
ALTER TABLE tokens ADD CONSTRAINT tokens_name_length CHECK (char_length(name) BETWEEN 1 AND 128);

-- 2. Entries of the synced lists, whether or not the token is in `tokens`
CREATE TABLE listed_tokens (
    chain_id BIGINT NOT NULL CHECK (chain_id > 0),
    address TEXT NOT NULL CHECK (address = lower(address)),
    source TEXT NOT NULL CHECK (source <> 'manual'),
    symbol TEXT NOT NULL,
    decimals SMALLINT NOT NULL CHECK (decimals BETWEEN 0 AND 36),
    name TEXT CHECK (char_length(name) BETWEEN 1 AND 128),
    PRIMARY KEY (chain_id, address, source)
);

CREATE INDEX listed_tokens_symbol_idx
    ON listed_tokens (chain_id, lower(symbol));

-- 3. Keep the original symbol, store a safe one: [A-Za-z0-9.+_$-], 1-20 characters
CREATE OR REPLACE FUNCTION safe_token_symbol(raw TEXT) RETURNS TEXT AS $$
    SELECT coalesce(
        nullif(left(regexp_replace(raw, '[^A-Za-z0-9.+_$-]', '', 'g'), 20), ''),
        'UNKNOWN'
    );
$$ LANGUAGE sql IMMUTABLE;

UPDATE tokens SET symbol_raw = symbol, symbol = safe_token_symbol(symbol);
ALTER TABLE tokens ALTER COLUMN symbol_raw SET NOT NULL;
ALTER TABLE tokens ADD CONSTRAINT tokens_symbol_safe CHECK (symbol ~ '^[A-Za-z0-9.+_$-]{1,20}$');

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

CREATE TRIGGER tokens_normalize_symbol BEFORE INSERT OR UPDATE OF symbol ON tokens
    FOR EACH ROW EXECUTE FUNCTION tokens_normalize_symbol();

-- 4. A new token is listed by every list that has its address with the same decimals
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

CREATE TRIGGER tokens_fill_listing BEFORE INSERT ON tokens
    FOR EACH ROW EXECUTE FUNCTION tokens_fill_listing();

-- 5. Symbol lookups
CREATE INDEX tokens_chain_symbol_idx
    ON tokens (chain_id, lower(symbol) text_pattern_ops);

CREATE INDEX tokens_listed_symbol_idx
    ON tokens (chain_id, lower(symbol)) WHERE listed_by <> '{}';

-- 6. Trust view: a token is suspicious when no list vouches for it and its symbol was
--    sanitised or copies the symbol of a listed token at another address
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
