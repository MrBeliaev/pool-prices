-- 1. Targets for composite foreign keys
ALTER TABLE dexes  ADD CONSTRAINT dexes_id_chain_key  UNIQUE (id, chain_id);
ALTER TABLE tokens ADD CONSTRAINT tokens_id_chain_key UNIQUE (id, chain_id);

-- 2. pools.chain_id, taken from the dex
ALTER TABLE pools ADD COLUMN chain_id BIGINT;
UPDATE pools p SET chain_id = d.chain_id FROM dexes d WHERE d.id = p.dex_id;
ALTER TABLE pools ALTER COLUMN chain_id SET NOT NULL;
ALTER TABLE pools DROP CONSTRAINT pools_dex_id_fkey;
ALTER TABLE pools ADD CONSTRAINT pools_dex_chain_fkey
    FOREIGN KEY (dex_id, chain_id) REFERENCES dexes (id, chain_id);
ALTER TABLE pools ADD CONSTRAINT pools_id_chain_key UNIQUE (id, chain_id);

-- 3. pool_tokens.chain_id, taken from the pool; tokens must be on the same chain
ALTER TABLE pool_tokens ADD COLUMN chain_id BIGINT;
UPDATE pool_tokens pt SET chain_id = p.chain_id FROM pools p WHERE p.id = pt.pool_id;
ALTER TABLE pool_tokens ALTER COLUMN chain_id SET NOT NULL;
ALTER TABLE pool_tokens DROP CONSTRAINT pool_tokens_pool_id_fkey;
ALTER TABLE pool_tokens DROP CONSTRAINT pool_tokens_token_id_fkey;
ALTER TABLE pool_tokens ADD CONSTRAINT pool_tokens_pool_chain_fkey
    FOREIGN KEY (pool_id, chain_id) REFERENCES pools (id, chain_id) ON DELETE CASCADE;
ALTER TABLE pool_tokens ADD CONSTRAINT pool_tokens_token_chain_fkey
    FOREIGN KEY (token_id, chain_id) REFERENCES tokens (id, chain_id);

-- 4. Fill chain_id automatically so inserts keep working without it
CREATE OR REPLACE FUNCTION pools_fill_chain() RETURNS trigger AS $$
BEGIN
    IF NEW.chain_id IS NULL THEN
        SELECT chain_id INTO NEW.chain_id FROM dexes WHERE id = NEW.dex_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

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

CREATE TRIGGER pool_tokens_fill_chain BEFORE INSERT ON pool_tokens
    FOR EACH ROW EXECUTE FUNCTION pool_tokens_fill_chain();

-- 5. Addresses are stored lowercase (find_pools compares lowercase)
ALTER TABLE tokens ADD CONSTRAINT tokens_address_lowercase CHECK (address = lower(address));
ALTER TABLE pools  ADD CONSTRAINT pools_addresses_lowercase
    CHECK (address = lower(address) AND hooks = lower(hooks));
ALTER TABLE dexes  ADD CONSTRAINT dexes_addresses_lowercase
    CHECK (factory_address = lower(factory_address) AND quoter_address = lower(quoter_address));
