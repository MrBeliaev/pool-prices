"""DB.find_tokens, DB.get_token and DB.get_trust against PostgreSQL."""

from collections.abc import AsyncGenerator
from pathlib import Path

import asyncpg
import pytest

from pool_prices.db import DB, FIND_TOKENS_SQL, like_prefix
from pool_prices.models import TokenSearch, TokenTrust
from tests.conftest import TEST_DATABASE_URL, Connect

needs_db = pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL is not set")

SCHEMA_SQL = (Path(__file__).parent.parent / "sql" / "schema.sql").read_text()

USDT = "0x" + "1" * 40
FAKE_USDT = "0x" + "0" * 39 + "1"  # sorts before the real one by address
USDC = "0x" + "2" * 40
UNKNOWN = "0x" + "3" * 40
BASE_USDC = "0x" + "4" * 40


@pytest.fixture
async def conn(connect: Connect) -> asyncpg.Connection:
    conn = await connect(SCHEMA_SQL)
    await conn.executemany(
        """INSERT INTO tokens (chain_id, address, symbol, decimals, is_intermediate, listed_by)
           VALUES ($1, $2, $3, 6, $4, $5)""",
        [
            (1, USDT, "USDT", False, ["uniswap"]),
            (1, FAKE_USDT, "USDT", False, []),
            (1, USDC, "USDC", True, ["uniswap", "manual"]),
            (1, UNKNOWN, "PEPE", False, []),
            (8453, BASE_USDC, "USDC", False, ["manual"]),
        ],
    )
    return conn


@pytest.fixture
async def db(conn: asyncpg.Connection) -> AsyncGenerator[DB]:
    yield DB(conn)


def addresses(found: TokenSearch) -> list[str]:
    return [token.address for token in found.tokens]


@needs_db
async def test_symbol_finds_the_listed_token_and_counts_the_hidden_fake(db: DB) -> None:
    found = await db.find_tokens(1, "usdt")

    assert addresses(found) == [USDT]
    assert found.hidden_suspicious == 1
    token = found.tokens[0]
    assert (token.symbol, token.decimals, token.chain_id) == ("USDT", 6, 1)
    assert (token.listed, token.listed_by, token.suspicious) == (True, ("uniswap",), False)


@needs_db
async def test_flag_shows_the_fake_after_the_real_token(db: DB) -> None:
    found = await db.find_tokens(1, "USDT", include_suspicious=True)

    assert addresses(found) == [USDT, FAKE_USDT]
    assert [token.suspicious for token in found.tokens] == [False, True]
    assert found.hidden_suspicious == 0


@needs_db
async def test_exact_address_finds_the_fake_without_the_flag(db: DB) -> None:
    found = await db.find_tokens(1, FAKE_USDT.upper().replace("0X", "0x"))

    assert addresses(found) == [FAKE_USDT]
    assert found.tokens[0].suspicious
    assert found.hidden_suspicious == 0


@needs_db
async def test_prefix_stays_on_its_chain_and_puts_intermediates_first(db: DB) -> None:
    assert addresses(await db.find_tokens(1, "us")) == [USDC, USDT]
    assert addresses(await db.find_tokens(8453, "us")) == [BASE_USDC]


@needs_db
async def test_exact_symbol_comes_before_intermediates(db: DB, conn: asyncpg.Connection) -> None:
    await conn.execute("UPDATE tokens SET symbol = 'USDTX' WHERE address = $1", USDC)

    assert addresses(await db.find_tokens(1, "usdt")) == [USDT, USDC]


@needs_db
@pytest.mark.parametrize("query", ["_", "%", "u%", "usd_", "\\", "", "  "])
async def test_wildcards_and_blank_queries_match_nothing(db: DB, query: str) -> None:
    assert await db.find_tokens(1, query, include_suspicious=True) == TokenSearch(
        tokens=(), hidden_suspicious=0
    )


@needs_db
async def test_underscore_matches_itself(db: DB, conn: asyncpg.Connection) -> None:
    await conn.execute("UPDATE tokens SET symbol = 'A_B' WHERE address = $1", UNKNOWN)

    assert addresses(await db.find_tokens(1, "a_")) == [UNKNOWN]


@needs_db
async def test_unknown_token_with_unique_symbol_is_found_as_unlisted(db: DB) -> None:
    found = await db.find_tokens(1, "pepe")

    assert addresses(found) == [UNKNOWN]
    assert (found.tokens[0].listed, found.tokens[0].suspicious) == (False, False)


@needs_db
async def test_limit_cuts_the_tokens_but_not_the_hidden_count(db: DB) -> None:
    found = await db.find_tokens(1, "us", limit=1)

    assert addresses(found) == [USDC]
    assert found.hidden_suspicious == 1


@needs_db
async def test_search_uses_the_symbol_index(conn: asyncpg.Connection) -> None:
    await conn.execute("SET enable_seqscan = off")
    await conn.execute("SET plan_cache_mode = force_custom_plan")

    rows = await conn.fetch("EXPLAIN " + FIND_TOKENS_SQL, 1, "usdt", "usdt%", False, 10)

    assert "tokens_chain_symbol_idx" in "\n".join(row[0] for row in rows)


@needs_db
async def test_get_token_by_address_in_any_case(db: DB) -> None:
    token = await db.get_token(8453, BASE_USDC.upper().replace("0X", "0x"))

    assert token is not None and (token.symbol, token.decimals) == ("USDC", 6)
    assert await db.get_token(1, BASE_USDC) is None


@needs_db
async def test_get_trust_returns_known_tokens_of_the_chain(db: DB) -> None:
    trust = await db.get_trust(1, [USDT, FAKE_USDT, UNKNOWN, BASE_USDC])

    assert trust == {
        USDT: TokenTrust(listed=True, suspicious=False),
        FAKE_USDT: TokenTrust(listed=False, suspicious=True),
        UNKNOWN: TokenTrust(listed=False, suspicious=False),
    }


def test_like_prefix_escapes_wildcards() -> None:
    assert like_prefix("a%b_c\\") == "a\\%b\\_c\\\\%"
