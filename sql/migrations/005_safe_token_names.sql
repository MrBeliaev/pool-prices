-- A token name is free text of its creator: keep the original, store a safe one

-- 1. Without tags, invisible and control characters, quotes, braces, links and addresses;
--    at most 64 characters. Nothing left: NULL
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

-- 2. Tokens: the original goes to name_raw
ALTER TABLE tokens ADD COLUMN name_raw TEXT;
ALTER TABLE tokens DROP CONSTRAINT tokens_name_length;
UPDATE tokens SET name_raw = name, name = safe_token_name(name) WHERE name IS NOT NULL;
ALTER TABLE tokens ADD CONSTRAINT tokens_name_safe
    CHECK (name IS NOT DISTINCT FROM safe_token_name(name));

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
CREATE TRIGGER tokens_normalize_name BEFORE INSERT OR UPDATE OF name ON tokens
    FOR EACH ROW EXECUTE FUNCTION tokens_normalize_name();

-- 3. Lists: only the safe name
ALTER TABLE listed_tokens DROP CONSTRAINT listed_tokens_name_check;
UPDATE listed_tokens SET name = safe_token_name(name) WHERE name IS NOT NULL;
ALTER TABLE listed_tokens ADD CONSTRAINT listed_tokens_name_safe
    CHECK (name IS NOT DISTINCT FROM safe_token_name(name));
