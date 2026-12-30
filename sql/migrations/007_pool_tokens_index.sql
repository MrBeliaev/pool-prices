-- Pools are searched by token, and the primary key (pool_id, token_id) does not help with that
CREATE INDEX pool_tokens_token_idx ON pool_tokens (token_id);
