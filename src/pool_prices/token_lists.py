import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import aiohttp
import asyncpg
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pool_prices.config import MANUAL_SOURCE, TokenListSource, get_settings
from pool_prices.logsafe import describe_error
from pool_prices.models import ADDRESS_PATTERN
from pool_prices.observability import configure_logging

logger = logging.getLogger(__name__)

LOCK_KEY = 0x746F6B6E  # arbitrary constant: only one sync at a time
MIN_KEEP_RATIO = 0.5
MAX_LIST_BYTES = 20 * 1024 * 1024
MAX_SYMBOL_LENGTH = 64
MAX_NAME_LENGTH = 128
FETCH_TIMEOUT_SECONDS = 30


class ListToken(BaseModel):
    model_config = ConfigDict(frozen=True)

    chainId: int = Field(alias="chainId", gt=0)
    address: str = Field(pattern=ADDRESS_PATTERN)
    symbol: str = Field(min_length=1)
    decimals: int = Field(ge=0, le=36)
    name: str | None = None


@dataclass(frozen=True, slots=True)
class ListedToken:
    address: str
    symbol: str
    decimals: int
    name: str | None = None


def clean_name(raw: str | None) -> str | None:
    if raw is None:
        return None
    printable = "".join(char for char in raw if char.isprintable() or char.isspace())
    name = " ".join(printable.split())[:MAX_NAME_LENGTH].rstrip()
    return name or None


async def fetch_list(session: aiohttp.ClientSession, url: str) -> list[dict[str, Any]]:
    timeout = aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS)
    async with session.get(url, timeout=timeout) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.content.iter_any():
            body += chunk
            if len(body) > MAX_LIST_BYTES:
                raise ValueError(f"token list is larger than {MAX_LIST_BYTES} bytes")
    data = json.loads(body)
    tokens = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(tokens, list):
        raise ValueError("not a token list: no `tokens` array")
    return tokens


def tokens_by_chain(raw: Sequence[Any], chain_ids: set[int]) -> dict[int, list[ListedToken]]:
    by_chains: dict[int, dict[str, ListedToken]] = {}
    skipped = 0
    for item in raw:
        try:
            token = ListToken.model_validate(item)
        except ValidationError:
            skipped += 1
            continue
        if token.chainId in chain_ids:
            address = token.address.lower()
            by_chains.setdefault(token.chainId, {})[address] = ListedToken(
                address, token.symbol[:MAX_SYMBOL_LENGTH], token.decimals, clean_name(token.name)
            )
    if skipped:
        logger.warning("token list: %d invalid entries skipped", skipped)
    return {chain_id: list(tokens.values()) for chain_id, tokens in by_chains.items()}


async def replace_listed(
    conn: asyncpg.Connection, source: str, chain_id: int, listed: Sequence[ListedToken]
) -> None:
    async with conn.transaction():
        before = await conn.fetchval(
            "SELECT count(*) FROM listed_tokens WHERE chain_id = $1 AND source = $2",
            chain_id,
            source,
        )
        if before and len(listed) < before * MIN_KEEP_RATIO:
            raise ValueError(f"{len(listed)} tokens listed, {before} before, not applied")
        await conn.execute(
            "DELETE FROM listed_tokens WHERE chain_id = $1 AND source = $2", chain_id, source
        )
        await conn.execute(
            """INSERT INTO listed_tokens (chain_id, source, address, symbol, decimals, name)
            SELECT $1, $2, l.address, safe_token_symbol(l.symbol), l.decimals,
                safe_token_name(l.name)
            FROM unnest($3::text[], $4::text[], $5::int[], $6::text[])
                AS l(address, symbol, decimals, name)""",
            chain_id,
            source,
            [token.address for token in listed],
            [token.symbol for token in listed],
            [token.decimals for token in listed],
            [token.name for token in listed],
        )


async def prune(conn: asyncpg.Connection, chain_ids: set[int], sources: set[str]) -> None:
    await conn.execute(
        """DELETE FROM listed_tokens
        WHERE NOT (chain_id = ANY($1::bigint[]) AND source = ANY($2::text[]))""",
        sorted(chain_ids),
        sorted(sources),
    )


async def refresh_tokens(conn: asyncpg.Connection) -> None:
    """Bring the listing of the tokens already in the database in line with listed_tokens.

    New tokens get theirs on insert, from the tokens_fill_listing trigger.
    """
    await conn.execute(
        """WITH fresh AS (
            SELECT
                t.id,
                array_remove(ARRAY[CASE WHEN $1 = ANY(t.listed_by) THEN $1 END], NULL)
                    || coalesce(array_agg(l.source ORDER BY l.source)
                        FILTER (WHERE l.source IS NOT NULL), '{}') AS listed_by,
                coalesce(t.name, (array_agg(l.name ORDER BY l.source)
                    FILTER (WHERE l.name IS NOT NULL))[1]) AS name
            FROM tokens t
            LEFT JOIN listed_tokens l
                ON l.chain_id = t.chain_id AND l.address = t.address AND l.decimals = t.decimals
            GROUP BY t.id
        )
        UPDATE tokens t SET listed_by = fresh.listed_by, name = fresh.name
        FROM fresh
        WHERE t.id = fresh.id
            AND (t.listed_by, t.name) IS DISTINCT FROM (fresh.listed_by, fresh.name)""",
        MANUAL_SOURCE,
    )
    mismatched = await conn.fetch(
        """SELECT t.chain_id, t.address, l.source FROM tokens t
        JOIN listed_tokens l ON l.chain_id = t.chain_id AND l.address = t.address
        WHERE l.decimals <> t.decimals
        ORDER BY t.id, l.source"""
    )
    for row in mismatched:
        logger.warning(
            "chain %s: %s lists %s with other decimals than the database, not listed",
            row["chain_id"],
            row["source"],
            row["address"],
        )


async def sync(
    conn: asyncpg.Connection,
    chain_ids: set[int],
    lists: Sequence[TokenListSource],
    session: aiohttp.ClientSession,
) -> bool:
    ok = True
    for item in lists:
        try:
            by_chain = tokens_by_chain(await fetch_list(session, str(item.url)), chain_ids)
        except Exception as error:
            logger.error("%s: token list fetch failed (%s)", item.source, describe_error(error))
            ok = False
            continue
        for chain_id in sorted(chain_ids):
            listed = by_chain.get(chain_id, [])
            try:
                await replace_listed(conn, item.source, chain_id, listed)
            except Exception as error:
                logger.error(
                    "%s: chain %s not synced (%s)", item.source, chain_id, describe_error(error)
                )
                ok = False
                continue
            logger.info(
                "%s: chain %s synced, %d listed",
                item.source,
                chain_id,
                len(listed),
            )
    await prune(conn, chain_ids, {item.source for item in lists})
    await refresh_tokens(conn)
    return ok


async def run(argv: list[str] | None = None) -> bool:
    parser = argparse.ArgumentParser(prog="python -m pool_prices.token_lists")
    parser.add_argument("command", choices=["sync"])
    parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level, json_format=settings.log_json)
    conn = await asyncpg.connect(settings.database_url)
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", LOCK_KEY)
        async with aiohttp.ClientSession() as session:
            return await sync(conn, set(settings.chain_ids), settings.token_lists, session)
    finally:
        await conn.close()


def main() -> None:
    sys.exit(0 if asyncio.run(run()) else 1)


if __name__ == "__main__":
    main()
