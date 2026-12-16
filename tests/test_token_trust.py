"""Token trust: listed_by, added_by, spoof-safe symbols (schema + migration 004)."""

from pathlib import Path

import asyncpg
import pytest

from tests.conftest import TEST_DATABASE_URL, Connect

pytestmark = pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL is not set")

ROOT = Path(__file__).parent.parent
SCHEMA_SQL = (ROOT / "sql" / "schema.sql").read_text()
SCHEMA_BEFORE_003_SQL = (Path(__file__).parent / "fixtures" / "schema_before_003.sql").read_text()
MIGRATION_003_SQL = (ROOT / "sql" / "migrations" / "003_chain_consistency.sql").read_text()
MIGRATION_004_SQL = (ROOT / "sql" / "migrations" / "004_token_trust.sql").read_text()
SEED_8453_SQL = (ROOT / "sql" / "seeds" / "8453.sql").read_text()

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
FAKE_WETH = "0x" + "f" * 40
OTHER = "0x" + "e" * 40


@pytest.fixture
async def db(connect: Connect) -> asyncpg.Connection:
    """Fresh database from sql/schema.sql."""
    return await connect(SCHEMA_SQL)


async def add_token(
    conn: asyncpg.Connection,
    address: str,
    symbol: str,
    *,
    chain_id: int = 1,
    listed_by: tuple[str, ...] = (),
) -> None:
    await conn.execute(
        """INSERT INTO tokens (chain_id, address, symbol, decimals, listed_by)
           VALUES ($1, $2, $3, 18, $4)""",
        chain_id,
        address,
        symbol,
        list(listed_by),
    )


async def symbols(conn: asyncpg.Connection, address: str) -> tuple[str, str]:
    row = await conn.fetchrow("SELECT symbol, symbol_raw FROM tokens WHERE address = $1", address)
    assert row is not None
    return row["symbol"], row["symbol_raw"]


async def trust(conn: asyncpg.Connection, address: str) -> tuple[bool, bool]:
    row = await conn.fetchrow(
        "SELECT listed, suspicious FROM token_trust WHERE address = $1", address
    )
    assert row is not None
    return row["listed"], row["suspicious"]


# --- symbol normalization ---


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("WETH", "WETH"),
        ("USDC.e", "USDC.e"),
        ("crvUSD", "crvUSD"),
        ("U$DC!!", "U$DC"),
        ("WΕTH 🚀", "WTH"),  # Greek capital epsilon, space and emoji are dropped
        ("🚀🚀", "UNKNOWN"),
        ("A" * 25, "A" * 20),
    ],
)
async def test_inserted_symbol_is_made_safe_and_raw_is_kept(
    db: asyncpg.Connection, raw: str, safe: str
) -> None:
    await add_token(db, OTHER, raw)

    assert await symbols(db, OTHER) == (safe, raw)


async def test_explicit_symbol_raw_wins_on_insert(db: asyncpg.Connection) -> None:
    await db.execute(
        """INSERT INTO tokens (chain_id, address, symbol, symbol_raw, decimals)
           VALUES (1, $1, 'ignored', 'Wrapped ETH', 18)""",
        OTHER,
    )

    assert await symbols(db, OTHER) == ("WrappedETH", "Wrapped ETH")


async def test_updated_symbol_is_made_safe_too(db: asyncpg.Connection) -> None:
    await add_token(db, OTHER, "USDC")

    await db.execute("UPDATE tokens SET symbol = 'U$DC!!' WHERE address = $1", OTHER)

    assert await symbols(db, OTHER) == ("U$DC", "U$DC!!")


async def test_update_of_other_columns_keeps_symbols(db: asyncpg.Connection) -> None:
    await add_token(db, OTHER, "WΕTH 🚀")

    await db.execute("UPDATE tokens SET is_intermediate = true WHERE address = $1", OTHER)

    assert await symbols(db, OTHER) == ("WTH", "WΕTH 🚀")


async def test_new_token_is_unlisted_and_has_no_author(db: asyncpg.Connection) -> None:
    await add_token(db, OTHER, "AAA")

    row = await db.fetchrow("SELECT listed_by, added_by FROM tokens WHERE address = $1", OTHER)

    assert row is not None
    assert (row["listed_by"], row["added_by"]) == ([], None)


async def test_unsafe_symbol_cannot_bypass_the_trigger(db: asyncpg.Connection) -> None:
    await db.execute("ALTER TABLE tokens DISABLE TRIGGER tokens_normalize_symbol")

    with pytest.raises(asyncpg.CheckViolationError, match="tokens_symbol_safe"):
        await db.execute(
            """INSERT INTO tokens (chain_id, address, symbol, symbol_raw, decimals)
               VALUES (1, $1, 'W ETH', 'W ETH', 18)""",
            OTHER,
        )


# --- token_trust ---


async def test_listed_token_is_trusted(db: asyncpg.Connection) -> None:
    await add_token(db, WETH, "WETH", listed_by=("uniswap",))

    assert await trust(db, WETH) == (True, False)


async def test_unlisted_token_with_unique_clean_symbol_is_not_suspicious(
    db: asyncpg.Connection,
) -> None:
    await add_token(db, WETH, "WETH", listed_by=("uniswap",))
    await add_token(db, OTHER, "PEPE")

    assert await trust(db, OTHER) == (False, False)


@pytest.mark.parametrize("symbol", ["WETH", "weth", "W ETH", "WΕTH 🚀WE"])
async def test_unlisted_token_copying_a_listed_symbol_is_suspicious(
    db: asyncpg.Connection, symbol: str
) -> None:
    await add_token(db, WETH, "WETH", listed_by=("uniswap",))
    await add_token(db, FAKE_WETH, symbol)

    assert await trust(db, FAKE_WETH) == (False, True)


async def test_unlisted_token_with_sanitised_symbol_is_suspicious(db: asyncpg.Connection) -> None:
    await add_token(db, OTHER, "PEPE 🐸")

    assert await trust(db, OTHER) == (False, True)


async def test_listed_token_with_sanitised_symbol_is_not_suspicious(
    db: asyncpg.Connection,
) -> None:
    await add_token(db, OTHER, "USD₮0", listed_by=("uniswap",))

    assert await trust(db, OTHER) == (True, False)


async def test_symbol_listed_on_another_chain_does_not_make_token_suspicious(
    db: asyncpg.Connection,
) -> None:
    await add_token(db, WETH, "WETH", listed_by=("uniswap",))
    await add_token(db, FAKE_WETH, "WETH", chain_id=8453)

    assert await trust(db, FAKE_WETH) == (False, False)


async def test_token_trust_has_a_row_per_token(db: asyncpg.Connection) -> None:
    await add_token(db, WETH, "WETH", listed_by=("uniswap", "manual"))
    await add_token(db, OTHER, "AAA")

    rows = await db.fetch("SELECT chain_id, address, listed_by FROM token_trust ORDER BY address")

    assert [tuple(r) for r in rows] == [
        (1, WETH, ["uniswap", "manual"]),
        (1, OTHER, []),
    ]


# --- migration 004 on existing data ---


@pytest.fixture
async def before_004(connect: Connect) -> asyncpg.Connection:
    """Database at migration 003, with tokens whose symbols predate the safety check."""
    conn = await connect(SCHEMA_BEFORE_003_SQL)
    async with conn.transaction():
        await conn.execute(MIGRATION_003_SQL)
    await conn.execute(
        """INSERT INTO tokens (id, chain_id, address, symbol, decimals, is_intermediate) VALUES
           (1, 1, $1, 'WETH', 18, true),
           (2, 1, $2, 'WΕTH 🚀', 18, false),
           (3, 1, $3, '🚀', 6, false)""",
        WETH,
        FAKE_WETH,
        OTHER,
    )
    await conn.execute("SELECT setval(pg_get_serial_sequence('tokens', 'id'), 3)")
    return conn


async def apply_migration_004(conn: asyncpg.Connection) -> None:
    async with conn.transaction():
        await conn.execute(MIGRATION_004_SQL)


async def test_migration_004_keeps_tokens_and_makes_old_symbols_safe(
    before_004: asyncpg.Connection,
) -> None:
    await apply_migration_004(before_004)

    rows = await before_004.fetch(
        """SELECT id, symbol, symbol_raw, decimals, is_intermediate, listed_by, added_by
           FROM tokens ORDER BY id"""
    )
    assert [tuple(r) for r in rows] == [
        (1, "WETH", "WETH", 18, True, [], None),
        (2, "WTH", "WΕTH 🚀", 18, False, [], None),
        (3, "UNKNOWN", "🚀", 6, False, [], None),
    ]


async def test_migration_004_enables_normalization_and_trust_view(
    before_004: asyncpg.Connection,
) -> None:
    await apply_migration_004(before_004)
    await before_004.execute("UPDATE tokens SET listed_by = '{manual}' WHERE id = 1")
    await before_004.execute(
        "INSERT INTO tokens (chain_id, address, symbol, decimals) VALUES (1, $1, 'W ETH', 18)",
        "0x" + "d" * 40,
    )

    assert await symbols(before_004, "0x" + "d" * 40) == ("WETH", "W ETH")
    assert await trust(before_004, WETH) == (True, False)
    assert await trust(before_004, "0x" + "d" * 40) == (False, True)
    assert await trust(before_004, FAKE_WETH) == (False, True)


async def test_migration_004_is_atomic(before_004: asyncpg.Connection) -> None:
    broken = MIGRATION_004_SQL + "\nSELECT 1 / 0;\n"

    with pytest.raises(asyncpg.DivisionByZeroError):
        async with before_004.transaction():
            await before_004.execute(broken)

    columns = await before_004.fetch(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = 'tokens'"""
    )
    assert "listed_by" not in {r["column_name"] for r in columns}
    assert await before_004.fetchval("SELECT symbol FROM tokens WHERE id = 2") == "WΕTH 🚀"


# --- seeds ---


async def test_seed_lists_base_core_tokens_as_manual_once(db: asyncpg.Connection) -> None:
    await db.execute(SEED_8453_SQL)
    await db.execute(SEED_8453_SQL)

    rows = await db.fetch(
        "SELECT symbol, listed_by FROM tokens WHERE chain_id = 8453 AND listed_by <> '{}'"
    )

    assert sorted((r["symbol"], r["listed_by"]) for r in rows) == [
        ("USDC", ["manual"]),
        ("WETH", ["manual"]),
    ]


async def test_seed_names_base_core_tokens_without_overwriting_names(
    db: asyncpg.Connection,
) -> None:
    await db.execute(SEED_8453_SQL)
    await db.execute(
        "UPDATE tokens SET name = 'Ether, wrapped' WHERE chain_id = 8453 AND symbol = 'WETH'"
    )
    await db.execute(SEED_8453_SQL)

    rows = await db.fetch("SELECT symbol, name FROM tokens WHERE chain_id = 8453")

    assert sorted((r["symbol"], r["name"]) for r in rows) == [
        ("USDC", "USD Coin"),
        ("WETH", "Ether, wrapped"),
    ]


@pytest.mark.parametrize("name", ["", "N" * 129])
async def test_token_name_is_one_to_128_characters(db: asyncpg.Connection, name: str) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match="tokens_name_length"):
        await db.execute(
            """INSERT INTO tokens (chain_id, address, symbol, decimals, name)
               VALUES (1, '0x00000000000000000000000000000000000000aa', 'TKN', 18, $1)""",
            name,
        )
