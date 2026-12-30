"""Stage 6: a pool, its dex and its tokens always live on one chain (schema + migration 003)."""

import os
import re
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from pool_prices.db import DB
from tests.conftest import Connect

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(DSN is None, reason="TEST_DATABASE_URL is not set")

ROOT = Path(__file__).parent.parent
SCHEMA_SQL = (ROOT / "sql" / "schema.sql").read_text()
SCHEMA_BEFORE_003_SQL = (Path(__file__).parent / "fixtures" / "schema_before_003.sql").read_text()
MIGRATION_003_SQL = (ROOT / "sql" / "migrations" / "003_chain_consistency.sql").read_text()
MIGRATION_004_SQL = (ROOT / "sql" / "migrations" / "004_token_trust.sql").read_text()
MIGRATION_005_SQL = (ROOT / "sql" / "migrations" / "005_safe_token_names.sql").read_text()
MIGRATION_006_SQL = (ROOT / "sql" / "migrations" / "006_chains.sql").read_text()
MIGRATION_007_SQL = (ROOT / "sql" / "migrations" / "007_pool_tokens_index.sql").read_text()
SEEDS_DIR = ROOT / "sql" / "seeds"

BASE = 8453
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
BASE_WETH = "0x" + "2" * 40
BASE_USDC = "0x" + "1" * 40
MAINNET_PAIR = "0x" + "a" * 40
BASE_PAIR = "0x" + "b" * 40


@pytest.fixture
async def new(connect: Connect) -> asyncpg.Connection:
    """Fresh database built from sql/schema.sql, with two chains seeded."""
    conn = await connect(SCHEMA_SQL)
    await seed_two_chains(conn)
    return conn


@pytest.fixture
async def old(connect: Connect) -> asyncpg.Connection:
    """Database as it was before migration 003, with two chains seeded."""
    conn = await connect(SCHEMA_BEFORE_003_SQL)
    await seed_two_chains(conn)
    return conn


async def seed_two_chains(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """INSERT INTO dexes (id, name, protocol, chain_id, factory_address, fee) VALUES
           (1, 'Uniswap V2', 'uniswap_v2', 1, $1, 3000),
           (2, 'Uniswap V2 Base', 'uniswap_v2', $2, $3, 3000)""",
        "0x" + "e" * 40,
        BASE,
        "0x" + "f" * 40,
    )
    await conn.execute(
        """INSERT INTO tokens (id, chain_id, address, symbol, decimals) VALUES
           (1, 1, $1, 'WETH', 18), (2, 1, $2, 'USDC', 6),
           (3, $3, $4, 'WETH', 18), (4, $3, $5, 'USDC', 6)""",
        WETH,
        USDC,
        BASE,
        BASE_WETH,
        BASE_USDC,
    )
    await conn.execute(
        "INSERT INTO pools (id, dex_id, address) VALUES (1, 1, $1), (2, 2, $2)",
        MAINNET_PAIR,
        BASE_PAIR,
    )
    await conn.execute(
        """INSERT INTO pool_tokens (pool_id, token_id, position) VALUES
           (1, 2, 0), (1, 1, 1), (2, 4, 0), (2, 3, 1)"""
    )
    for table in ("dexes", "tokens", "pools"):  # explicit ids above: move SERIALs past them
        await conn.execute(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), max(id)) FROM {table}"
        )


# --- chain_id is filled automatically ---


async def test_pool_chain_id_is_taken_from_its_dex(new: asyncpg.Connection) -> None:
    rows = await new.fetch("SELECT id, chain_id FROM pools ORDER BY id")

    assert [(r["id"], r["chain_id"]) for r in rows] == [(1, 1), (2, BASE)]


async def test_pool_token_chain_id_is_taken_from_its_pool(new: asyncpg.Connection) -> None:
    rows = await new.fetch("SELECT pool_id, chain_id FROM pool_tokens ORDER BY pool_id, position")

    assert [(r["pool_id"], r["chain_id"]) for r in rows] == [(1, 1), (1, 1), (2, BASE), (2, BASE)]


async def test_positional_pool_tokens_insert_keeps_working(new: asyncpg.Connection) -> None:
    """chain_id is the last column, so `VALUES (pool, token, position)` still lines up."""
    await new.execute("INSERT INTO pools (id, dex_id, address) VALUES (3, 1, $1)", "0x" + "3" * 40)

    await new.execute("INSERT INTO pool_tokens VALUES (3, 1, 0), (3, 2, 1)")

    rows = await new.fetch("SELECT token_id, position, chain_id FROM pool_tokens WHERE pool_id = 3")
    assert sorted(tuple(r) for r in rows) == [(1, 0, 1), (2, 1, 1)]


@pytest.mark.parametrize("table", ["pools", "pool_tokens"])
async def test_chain_id_is_the_last_column(new: asyncpg.Connection, table: str) -> None:
    columns = await new.fetch(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = $1
           ORDER BY ordinal_position""",
        table,
    )

    assert columns[-1]["column_name"] == "chain_id"


# --- cross-chain links are impossible ---


async def test_pool_cannot_take_a_token_of_another_chain(new: asyncpg.Connection) -> None:
    await new.execute("INSERT INTO pools (id, dex_id, address) VALUES (3, 1, $1)", "0x" + "3" * 40)

    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await new.execute("INSERT INTO pool_tokens (pool_id, token_id, position) VALUES (3, 3, 0)")


async def test_pool_with_explicit_wrong_chain_id_is_rejected(new: asyncpg.Connection) -> None:
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await new.execute(
            "INSERT INTO pools (id, dex_id, address, chain_id) VALUES (3, 1, $1, $2)",
            "0x" + "3" * 40,
            BASE,
        )


async def test_pool_token_with_explicit_wrong_chain_id_is_rejected(
    new: asyncpg.Connection,
) -> None:
    await new.execute("INSERT INTO pools (id, dex_id, address) VALUES (3, 1, $1)", "0x" + "3" * 40)

    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await new.execute(
            "INSERT INTO pool_tokens (pool_id, token_id, position, chain_id) VALUES (3, 1, 0, $1)",
            BASE,
        )


async def test_pool_of_unknown_dex_is_rejected(new: asyncpg.Connection) -> None:
    with pytest.raises((asyncpg.NotNullViolationError, asyncpg.ForeignKeyViolationError)):
        await new.execute(
            "INSERT INTO pools (dex_id, address, fee) VALUES (999, $1, 3000)", "0x" + "3" * 40
        )


async def test_dex_cannot_move_to_another_chain_while_pools_use_it(
    new: asyncpg.Connection,
) -> None:
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await new.execute("UPDATE dexes SET chain_id = 10 WHERE id = 1")


async def test_token_cannot_move_to_another_chain_while_pools_use_it(
    new: asyncpg.Connection,
) -> None:
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await new.execute("UPDATE tokens SET chain_id = 10 WHERE id = 1")


async def test_unused_dex_and_token_can_still_be_edited(new: asyncpg.Connection) -> None:
    await new.execute(
        "INSERT INTO dexes (id, name, protocol, chain_id, factory_address, fee)"
        " VALUES (3, 'spare', 'uniswap_v2', 1, $1, 3000)",
        "0x" + "c" * 40,
    )
    await new.execute(
        "INSERT INTO tokens (id, chain_id, address, symbol, decimals) VALUES (5, 1, $1, 'X', 18)",
        "0x" + "d" * 40,
    )

    await new.execute("UPDATE dexes SET chain_id = 10 WHERE id = 3")
    await new.execute("UPDATE tokens SET chain_id = 10 WHERE id = 5")


async def test_deleting_a_pool_deletes_its_pool_tokens(new: asyncpg.Connection) -> None:
    await new.execute("DELETE FROM pools WHERE id = 1")

    assert await new.fetchval("SELECT count(*) FROM pool_tokens WHERE pool_id = 1") == 0
    assert await new.fetchval("SELECT count(*) FROM pool_tokens WHERE pool_id = 2") == 2


# --- addresses are stored lowercase ---

UPPER = "0x" + "AB" * 20


@pytest.mark.parametrize(
    ("sql", "args", "constraint"),
    [
        (
            "INSERT INTO tokens (chain_id, address, symbol, decimals) VALUES (1, $1, 'X', 18)",
            (UPPER,),
            "tokens_address_lowercase",
        ),
        (
            "INSERT INTO pools (dex_id, address) VALUES (1, $1)",
            (UPPER,),
            "pools_addresses_lowercase",
        ),
        (
            "INSERT INTO pools (dex_id, address, fee, tick_spacing, hooks)"
            " VALUES (1, $1, 500, 10, $2)",
            ("0x" + "ab" * 32, UPPER),
            "pools_addresses_lowercase",
        ),
        (
            "INSERT INTO dexes (name, protocol, chain_id, factory_address, fee)"
            " VALUES ('x', 'uniswap_v2', 1, $1, 3000)",
            (UPPER,),
            "dexes_addresses_lowercase",
        ),
        (
            "INSERT INTO dexes (name, protocol, chain_id, factory_address, quoter_address)"
            " VALUES ('x', 'uniswap_v3', 1, $1, $2)",
            ("0x" + "c" * 40, UPPER),
            "dexes_addresses_lowercase",
        ),
    ],
    ids=["token", "pool", "pool-hooks", "dex-factory", "dex-quoter"],
)
async def test_mixed_case_address_is_rejected(
    new: asyncpg.Connection, sql: str, args: tuple[Any, ...], constraint: str
) -> None:
    with pytest.raises(asyncpg.CheckViolationError, match=constraint):
        await new.execute(sql, *args)


async def test_null_quoter_and_hooks_are_allowed(new: asyncpg.Connection) -> None:
    await new.execute(
        "INSERT INTO dexes (id, name, protocol, chain_id, factory_address, fee)"
        " VALUES (3, 'x', 'uniswap_v2', 1, $1, 3000)",
        "0x" + "c" * 40,
    )
    await new.execute("INSERT INTO pools (id, dex_id, address) VALUES (3, 3, $1)", "0x" + "3" * 40)

    row = await new.fetchrow("SELECT hooks, chain_id FROM pools WHERE id = 3")
    assert row is not None
    assert (row["hooks"], row["chain_id"]) == (None, 1)


# --- find_pools ---


async def test_find_pools_returns_pools_of_the_requested_chain(new: asyncpg.Connection) -> None:
    db = DB(new)

    on_mainnet = await db.find_pools(1, WETH, USDC)
    on_base = await db.find_pools(BASE, BASE_WETH, BASE_USDC)

    assert [p.address for p in on_mainnet] == [MAINNET_PAIR]
    assert [p.address for p in on_base] == [BASE_PAIR]
    assert await db.find_pools(BASE, WETH, USDC) == []


async def test_find_pools_ignores_pool_whose_dex_is_on_another_chain(
    old: asyncpg.Connection,
) -> None:
    """Before 003 the DB accepted this row; find_pools must not hand it to chain 1."""
    await old.execute("INSERT INTO pools (id, dex_id, address) VALUES (3, 2, $1)", "0x" + "3" * 40)
    await old.execute("INSERT INTO pool_tokens VALUES (3, 2, 0), (3, 1, 1)")

    pools = await DB(old).find_pools(1, WETH, USDC)

    assert [p.address for p in pools] == [MAINNET_PAIR]


# --- migration 003 ---


async def apply_migration_003(conn: asyncpg.Connection) -> None:
    async with conn.transaction():
        await conn.execute(MIGRATION_003_SQL)


async def test_migration_003_fills_chain_ids_and_keeps_data(old: asyncpg.Connection) -> None:
    await apply_migration_003(old)

    pools = await old.fetch("SELECT id, chain_id FROM pools ORDER BY id")
    assert [(r["id"], r["chain_id"]) for r in pools] == [(1, 1), (2, BASE)]
    pool_tokens = await old.fetch("SELECT pool_id, chain_id FROM pool_tokens ORDER BY pool_id")
    assert [r["chain_id"] for r in pool_tokens] == [1, 1, BASE, BASE]
    assert [p.address for p in await DB(old).find_pools(BASE, BASE_WETH, BASE_USDC)] == [BASE_PAIR]


async def test_migration_003_enables_cross_chain_protection(old: asyncpg.Connection) -> None:
    await apply_migration_003(old)
    await old.execute("INSERT INTO pools (id, dex_id, address) VALUES (3, 1, $1)", "0x" + "3" * 40)

    assert await old.fetchval("SELECT chain_id FROM pools WHERE id = 3") == 1
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await old.execute("INSERT INTO pool_tokens VALUES (3, 3, 0)")


async def test_migration_003_refuses_inconsistent_data_and_changes_nothing(
    old: asyncpg.Connection,
) -> None:
    await old.execute("INSERT INTO pools (id, dex_id, address) VALUES (3, 2, $1)", "0x" + "3" * 40)
    await old.execute("INSERT INTO pool_tokens VALUES (3, 2, 0), (3, 1, 1)")

    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await apply_migration_003(old)

    assert "chain_id" not in await column_names(old, "pools")
    assert "chain_id" not in await column_names(old, "pool_tokens")


async def test_migration_003_refuses_mixed_case_addresses(old: asyncpg.Connection) -> None:
    await old.execute("UPDATE tokens SET address = upper(address) WHERE id = 1")

    with pytest.raises(asyncpg.CheckViolationError, match="tokens_address_lowercase"):
        await apply_migration_003(old)


async def column_names(conn: asyncpg.Connection, table: str) -> list[str]:
    rows = await conn.fetch(
        """SELECT column_name FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = $1""",
        table,
    )
    return [r["column_name"] for r in rows]


async def structure(conn: asyncpg.Connection) -> dict[str, list[tuple[Any, ...]]]:
    """Schema shape, ignoring auto-generated constraint and index names."""
    columns = await conn.fetch(
        """SELECT table_name, ordinal_position, column_name, data_type, is_nullable,
                  column_default
           FROM information_schema.columns
           WHERE table_schema = current_schema()
           ORDER BY table_name, ordinal_position"""
    )
    constraints = await conn.fetch(
        """SELECT c.conrelid::regclass::text AS tbl, c.contype, pg_get_constraintdef(c.oid) AS def
           FROM pg_constraint c
           WHERE c.connamespace = current_schema()::regnamespace AND c.contype <> 'n'"""
    )
    triggers = await conn.fetch(
        """SELECT event_object_table, trigger_name, action_timing, event_manipulation,
                  action_statement
           FROM information_schema.triggers
           WHERE trigger_schema = current_schema()"""
    )
    indexes = await conn.fetch(
        """SELECT i.indexdef
           FROM pg_indexes i
           WHERE i.schemaname = current_schema()
             AND NOT EXISTS (
               SELECT 1 FROM pg_constraint c
               WHERE c.conindid = format('%I.%I', i.schemaname, i.indexname)::regclass
             )"""
    )
    schema = await conn.fetchval("SELECT current_schema()")
    return {
        "columns": [
            (
                r["table_name"],
                r["ordinal_position"],
                r["column_name"],
                r["data_type"],
                r["is_nullable"],
                _normalize_default(r["column_default"]),
            )
            for r in columns
        ],  # fmt: skip
        "constraints": sorted((r["tbl"], r["contype"], r["def"]) for r in constraints),
        "triggers": sorted(tuple(r) for r in triggers),
        "indexes": sorted(r["indexdef"].replace(f"{schema}.", "") for r in indexes),
    }


def _normalize_default(default: str | None) -> str | None:
    """Serial defaults name the sequence with the schema: nextval('schema.t_id_seq'::regclass)."""
    return re.sub(r"nextval\('[^']*?(\w+_seq)'", r"nextval('\1'", default) if default else None


FUNCTIONS_SQL = """
    SELECT proname::text, prosrc, provolatile FROM pg_proc
    WHERE pronamespace = current_schema()::regnamespace
    ORDER BY proname
"""
VIEWS_SQL = """
    SELECT viewname::text, definition FROM pg_views
    WHERE schemaname = current_schema()
    ORDER BY viewname
"""


async def test_migrations_bring_old_schema_to_schema_sql(
    old: asyncpg.Connection, new: asyncpg.Connection
) -> None:
    """schema_before_003 + every later migration == schema.sql."""
    await apply_migration_003(old)
    async with old.transaction():
        await old.execute(MIGRATION_004_SQL)
    async with old.transaction():
        await old.execute(MIGRATION_005_SQL)
    async with old.transaction():
        await old.execute(MIGRATION_006_SQL)
    async with old.transaction():
        await old.execute(MIGRATION_007_SQL)

    migrated, fresh = await structure(old), await structure(new)

    for part in ("columns", "constraints", "triggers", "indexes"):
        assert migrated[part] == fresh[part], part
    for sql in (FUNCTIONS_SQL, VIEWS_SQL):
        assert await old.fetch(sql) == await new.fetch(sql)


# --- seeds ---

SEED_FILES = sorted(SEEDS_DIR.glob("*.sql")) if SEEDS_DIR.exists() else []
CHAIN_SEEDS = {path.name: path.read_text() for path in SEED_FILES if path.stem.isdecimal()}


@pytest.mark.parametrize("path", SEED_FILES, ids=[p.name for p in SEED_FILES])
def test_seed_file_is_named_by_chain_id_or_is_a_template(path: Path) -> None:
    """`8453.sql` is applied to chain 8453; `_template.sql` and the like are skipped."""
    assert re.fullmatch(r"\d+|_[\w-]+", path.stem), (
        f"{path.name}: name seeds <chain_id>.sql, templates _<name>.sql"
    )


async def counts(conn: asyncpg.Connection) -> dict[str, int]:
    return {
        table: await conn.fetchval(f"SELECT count(*) FROM {table}")
        for table in ("dexes", "tokens", "pools", "pool_tokens")
    }


@pytest.mark.parametrize("name", list(CHAIN_SEEDS))
async def test_seed_is_idempotent_and_touches_only_its_chain(
    new: asyncpg.Connection, name: str
) -> None:
    chain_id = int(name.removesuffix(".sql"))
    before = await counts(new)

    await new.execute(CHAIN_SEEDS[name])
    after_first = await counts(new)
    await new.execute(CHAIN_SEEDS[name])

    assert await counts(new) == after_first
    assert after_first["dexes"] > before["dexes"]
    assert after_first["pools"] > before["pools"]
    for table in ("dexes", "tokens", "pools", "pool_tokens"):
        foreign = await new.fetchval(
            f"SELECT count(*) FROM {table} WHERE chain_id NOT IN (1, $1, $2)", BASE, chain_id
        )
        assert foreign == 0, table
    lonely_pools = await new.fetch(
        """SELECT p.address FROM pools p
           LEFT JOIN pool_tokens pt ON pt.pool_id = p.id
           WHERE p.chain_id = $1
           GROUP BY p.id, p.address
           HAVING count(pt.token_id) < 2""",
        chain_id,
    )
    assert [r["address"] for r in lonely_pools] == [], "every seeded pool needs its tokens"

    wrapped = await new.fetch(
        "SELECT symbol, listed_by FROM tokens WHERE chain_id = $1 AND is_wrapped_native", chain_id
    )
    assert [tuple(r) for r in wrapped] == [("WETH", ["manual"])]
    seeded = await new.fetch("SELECT chain_id, type FROM chains")
    assert [tuple(r) for r in seeded] == [(chain_id, "evm")]


async def test_migration_006_names_chains_and_flags_the_wrapped_native(
    old: asyncpg.Connection,
) -> None:
    await old.execute(MIGRATION_006_SQL)

    rows = await old.fetch("SELECT chain_id, address FROM tokens WHERE is_wrapped_native")

    chains = await old.fetch("SELECT chain_id, name, type FROM chains ORDER BY chain_id")
    assert [tuple(r) for r in rows] == [(1, WETH)]
    assert [tuple(r) for r in chains] == [(1, "Ethereum", "evm"), (BASE, "Base", "evm")]
