import json
from collections.abc import AsyncGenerator, Iterable, Sequence
from contextlib import asynccontextmanager
from typing import Any, Protocol

import asyncpg

from pool_prices.models import (
    Dex,
    ListedToken,
    Pool,
    Token,
    TokenCard,
    TokenMatch,
    TokenSearch,
    TokenTrust,
)

GET_DEXES_SQL = """
    SELECT id, name, protocol, chain_id, factory_address, quoter_address, fee
    FROM dexes
    WHERE id = ANY($1::int[])
"""

FIND_POOLS_SQL = """
    SELECT
        p.address,
        p.dex_id,
        p.fee,
        p.tick_spacing,
        p.hooks,
        json_agg(
            json_build_object(
                'chain_id', t.chain_id,
                'address',  t.address,
                'symbol',   t.symbol,
                'decimals', t.decimals
            )
            ORDER BY pt.position
        ) AS tokens
    FROM pools p
    JOIN dexes d        ON d.id = p.dex_id
    JOIN pool_tokens pt ON pt.pool_id = p.id
    JOIN tokens t       ON t.id = pt.token_id
    WHERE d.chain_id = $1
      AND p.id IN (
        SELECT pt2.pool_id
        FROM pool_tokens pt2
        JOIN tokens t2 ON t2.id = pt2.token_id
        WHERE t2.chain_id = $1 AND t2.address = ANY($2::text[])
        GROUP BY pt2.pool_id
        HAVING count(DISTINCT t2.address) = 2
      )
    GROUP BY p.id
    ORDER BY p.id
"""

GET_CHAIN_NAME_SQL = "SELECT name FROM chains WHERE chain_id = $1"

GET_TOKEN_SQL = """
    SELECT chain_id, address, symbol, decimals
    FROM tokens
    WHERE chain_id = $1 AND address = $2
"""

GET_INTERMEDIATE_TOKENS_SQL = """
    SELECT chain_id, address, symbol, decimals
    FROM tokens
    WHERE chain_id = $1 AND is_intermediate AND listed_by <> '{}'
    ORDER BY id
    LIMIT 20
"""

GET_WRAPPED_NATIVE_SQL = """
    SELECT chain_id, address, symbol, decimals
    FROM tokens
    WHERE chain_id = $1 AND is_wrapped_native AND listed_by <> '{}'
"""

GET_TOKEN_CARD_SQL = """
    SELECT
        t.chain_id, t.address, t.symbol, t.decimals, t.name,
        tt.listed, tt.listed_by, tt.suspicious,
        t.symbol_raw <> t.symbol AS symbol_changed
    FROM tokens t
    JOIN token_trust tt ON tt.chain_id = t.chain_id AND tt.address = t.address
    WHERE t.chain_id = $1 AND t.address = $2
"""

GET_LISTED_WITH_SYMBOL_SQL = """
    SELECT address, array_agg(DISTINCT source ORDER BY source) AS listed_by
    FROM (
        SELECT address, symbol, unnest(listed_by) AS source FROM tokens WHERE chain_id = $1
        UNION ALL
        SELECT address, symbol, source FROM listed_tokens WHERE chain_id = $1
    ) AS known
    WHERE lower(symbol) = lower($2) AND address <> $3
    GROUP BY address
    ORDER BY address
    LIMIT 5
"""

GET_TRUST_SQL = """
    SELECT address, listed, suspicious
    FROM token_trust
    WHERE chain_id = $1 AND address = ANY($2::text[])
"""

FIND_TOKENS_SQL = """
    SELECT
        t.chain_id, t.address, t.symbol, t.decimals, t.name,
        tt.listed, tt.listed_by, tt.suspicious
    FROM tokens t
    JOIN token_trust tt ON tt.chain_id = t.chain_id AND tt.address = t.address
    WHERE t.chain_id = $1
      AND (t.address = $2 OR lower(t.symbol) LIKE $3)
      AND ($4 OR t.address = $2 OR NOT tt.suspicious)
    ORDER BY
        tt.listed DESC,
        lower(t.symbol) = $2 DESC,
        t.is_intermediate DESC,
        lower(t.symbol),
        t.address
    LIMIT $5
"""

COUNT_HIDDEN_SQL = """
    SELECT count(*) AS hidden
    FROM tokens t
    JOIN token_trust tt ON tt.chain_id = t.chain_id AND tt.address = t.address
    WHERE t.chain_id = $1
      AND lower(t.symbol) LIKE $3
      AND t.address <> $2
      AND tt.suspicious
"""


class Row(Protocol):
    def keys(self) -> Iterable[str]: ...

    def __getitem__(self, key: str, /) -> Any: ...


class SupportsQueries(Protocol):
    async def fetch(self, query: str, *args: Any) -> Sequence[Row]: ...

    async def fetchrow(self, query: str, *args: Any) -> Row | None: ...


def dex_from_row(row: Row) -> Dex:
    return Dex.model_validate(dict(row))


def pool_from_row(row: Row) -> Pool:
    data = dict(row)

    if isinstance(data["tokens"], str):
        data["tokens"] = json.loads(data["tokens"])

    return Pool.model_validate(data)


def like_prefix(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


class DB:
    def __init__(self, pool: SupportsQueries) -> None:
        self._pool = pool

    async def get_dexes(self, dex_ids: Sequence[int]) -> dict[int, Dex]:
        if not dex_ids:
            return {}
        rows = await self._pool.fetch(GET_DEXES_SQL, list(dex_ids))
        return {dex.id: dex for dex in map(dex_from_row, rows)}

    async def ping(self) -> None:
        await self._pool.fetchrow("SELECT 1")

    async def find_pools(self, chain_id: int, token_a: str, token_b: str) -> list[Pool]:
        addresses = [token_a.lower(), token_b.lower()]
        rows = await self._pool.fetch(FIND_POOLS_SQL, chain_id, addresses)
        return [pool_from_row(row) for row in rows]

    async def get_chain_name(self, chain_id: int) -> str:
        row = await self._pool.fetchrow(GET_CHAIN_NAME_SQL, chain_id)
        return str(row["name"]) if row is not None else f"chain {chain_id}"

    async def get_intermediates(self, chain_id: int) -> list[str]:
        return [token.address for token in await self.get_intermediate_tokens(chain_id)]

    async def get_intermediate_tokens(self, chain_id: int) -> tuple[Token, ...]:
        rows = await self._pool.fetch(GET_INTERMEDIATE_TOKENS_SQL, chain_id)
        return tuple(Token.model_validate(dict(row)) for row in rows)

    async def get_wrapped_native(self, chain_id: int) -> Token | None:
        row = await self._pool.fetchrow(GET_WRAPPED_NATIVE_SQL, chain_id)
        return Token.model_validate(dict(row)) if row is not None else None

    async def get_token_card(self, chain_id: int, address: str) -> TokenCard | None:
        row = await self._pool.fetchrow(GET_TOKEN_CARD_SQL, chain_id, address.lower())
        if row is None:
            return None
        card = TokenCard.model_validate(dict(row))
        same = await self._pool.fetch(
            GET_LISTED_WITH_SYMBOL_SQL, chain_id, card.symbol, card.address
        )
        listed = tuple(ListedToken.model_validate(dict(row)) for row in same)
        return card.model_copy(update={"listed_with_same_symbol": listed})

    async def get_token(self, chain_id: int, address: str) -> Token | None:
        row = await self._pool.fetchrow(GET_TOKEN_SQL, chain_id, address.lower())
        return None if row is None else Token.model_validate(dict(row))

    async def get_trust(self, chain_id: int, addresses: Sequence[str]) -> dict[str, TokenTrust]:
        rows = await self._pool.fetch(GET_TRUST_SQL, chain_id, [a.lower() for a in addresses])
        return {
            row["address"]: TokenTrust(listed=row["listed"], suspicious=row["suspicious"])
            for row in rows
        }

    async def find_tokens(
        self, chain_id: int, query: str, *, limit: int = 10, include_suspicious: bool = False
    ) -> TokenSearch:
        needle = query.strip().lower()
        if not needle:
            return TokenSearch(tokens=(), hidden_suspicious=0)
        pattern = like_prefix(needle)
        rows = await self._pool.fetch(
            FIND_TOKENS_SQL, chain_id, needle, pattern, include_suspicious, limit
        )
        hidden = 0
        if not include_suspicious:
            row = await self._pool.fetchrow(COUNT_HIDDEN_SQL, chain_id, needle, pattern)
            hidden = 0 if row is None else row["hidden"]
        return TokenSearch(
            tokens=tuple(TokenMatch.model_validate(dict(row)) for row in rows),
            hidden_suspicious=hidden,
        )


@asynccontextmanager
async def open_db(dsn: str, *, min_size: int = 1, max_size: int = 10) -> AsyncGenerator[DB]:

    pool = await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size)
    if pool is None:
        raise RuntimeError("could not create connection pool")
    try:
        yield DB(pool)
    finally:
        await pool.close()
