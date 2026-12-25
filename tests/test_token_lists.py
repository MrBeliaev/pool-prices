"""Token list sync: fetch, validate, store in listed_tokens, refresh known tokens."""

import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pool_prices import token_lists
from pool_prices.config import TokenListSource
from pool_prices.token_lists import (
    ListedToken,
    clean_name,
    fetch_list,
    prune,
    refresh_tokens,
    sync,
    tokens_by_chain,
)
from tests.conftest import Connect
from tests.fakechain import addr

SCHEMA_SQL = (Path(__file__).parent.parent / "sql" / "schema.sql").read_text()

BASE = 8453
UNI = TokenListSource(source="uni", url="https://lists.example/uni.json")
CG = TokenListSource(source="cg", url="https://lists.example/cg.json")
A, B, C, D = addr(0xA1), addr(0xB2), addr(0xC3), addr(0xD4)


def entry(
    address: str,
    symbol: str = "TKN",
    decimals: int = 18,
    chain_id: int = 1,
    name: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "chainId": chain_id,
        "address": address,
        "symbol": symbol,
        "decimals": decimals,
    }
    if name is not None:
        item["name"] = name
    return item


# --- tokens_by_chain ---


def test_tokens_by_chain_keeps_enabled_chains_and_lowercases_addresses() -> None:
    mixed_case = "0x" + "Ab" * 20
    raw = [entry(mixed_case, "AAA", 6), entry(B, "BBB", chain_id=BASE), entry(C, chain_id=10)]

    result = tokens_by_chain(raw, {1, BASE})

    assert result == {
        1: [ListedToken(mixed_case.lower(), "AAA", 6)],
        BASE: [ListedToken(B, "BBB", 18)],
    }


def test_tokens_by_chain_keeps_one_token_per_address() -> None:
    raw = [entry(A, "OLD"), entry(A.upper().replace("0X", "0x"), "NEW")]

    assert tokens_by_chain(raw, {1}) == {1: [ListedToken(A, "NEW", 18)]}


def test_tokens_by_chain_skips_invalid_entries_and_counts_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw: list[Any] = [
        entry(A),
        entry("0x1234", "SHORT"),
        entry(B, decimals=77),
        entry(C, symbol=""),
        {"address": D, "symbol": "NOCHAIN", "decimals": 18},
        entry(D, chain_id=0),
        "not an object",
    ]

    with caplog.at_level(logging.WARNING, logger=token_lists.__name__):
        result = tokens_by_chain(raw, {1})

    assert result == {1: [ListedToken(A, "TKN", 18)]}
    assert "6 invalid entries skipped" in caplog.text


def test_tokens_by_chain_cuts_long_symbols() -> None:
    result = tokens_by_chain([entry(A, "X" * 100)], {1})

    assert result[1][0].symbol == "X" * 64


# --- fetch_list ---


@asynccontextmanager
async def serve(handler: Callable[[web.Request], Any]) -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_get("/list.json", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        yield str(server.make_url("/list.json"))
    finally:
        await server.close()


async def test_fetch_list_returns_raw_tokens() -> None:
    body = {"name": "Test", "tokens": [entry(A), entry(B)]}

    async def handler(request: web.Request) -> web.Response:
        return web.json_response(body)

    async with serve(handler) as url, aiohttp.ClientSession() as session:
        assert await fetch_list(session, url) == body["tokens"]


@pytest.mark.parametrize("body", [{"name": "x"}, {"tokens": {"a": 1}}, [entry(A)], "tokens"])
async def test_fetch_list_rejects_json_that_is_not_a_token_list(body: Any) -> None:
    async def handler(request: web.Request) -> web.Response:
        return web.json_response(body)

    async with serve(handler) as url, aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="not a token list"):
            await fetch_list(session, url)


async def test_fetch_list_rejects_oversized_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(token_lists, "MAX_LIST_BYTES", 100)

    async def handler(request: web.Request) -> web.Response:
        return web.json_response({"tokens": [entry(addr(i)) for i in range(10)]})

    async with serve(handler) as url, aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="larger than 100 bytes"):
            await fetch_list(session, url)


async def test_fetch_list_reads_a_large_list_to_the_end() -> None:
    """A big body arrives in many chunks: one read() returns only the first of them."""
    listed = [entry(addr(i), name="N" * 100) for i in range(1, 5001)]  # about 1 MB

    async def handler(request: web.Request) -> web.Response:
        return web.json_response({"tokens": listed})

    async with serve(handler) as url, aiohttp.ClientSession() as session:
        assert await fetch_list(session, url) == listed


async def test_fetch_list_raises_on_http_error() -> None:
    async def handler(request: web.Request) -> web.Response:
        return web.Response(status=404)

    async with serve(handler) as url, aiohttp.ClientSession() as session:
        with pytest.raises(aiohttp.ClientResponseError):
            await fetch_list(session, url)


# --- sync ---


@pytest.fixture
async def db(connect: Connect) -> asyncpg.Connection:
    return await connect(SCHEMA_SQL)


@pytest.fixture
def lists(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """URL -> token list entries (or an exception to raise) served by a fake fetch_list."""
    served: dict[str, Any] = {}

    async def fake_fetch_list(session: aiohttp.ClientSession, url: str) -> list[dict[str, Any]]:
        value = served[url]
        if isinstance(value, Exception):
            raise value
        return list(value)

    monkeypatch.setattr(token_lists, "fetch_list", fake_fetch_list)
    yield served


async def run_sync(db: asyncpg.Connection, sources: list[TokenListSource], *chain_ids: int) -> bool:
    async with aiohttp.ClientSession() as session:
        return await sync(db, set(chain_ids or (1,)), sources, session)


async def add_entry(
    db: asyncpg.Connection,
    address: str,
    source: str = "uni",
    *,
    decimals: int = 18,
    chain_id: int = 1,
    name: str | None = None,
) -> None:
    await db.execute(
        """INSERT INTO listed_tokens (chain_id, address, source, symbol, decimals, name)
           VALUES ($1, $2, $3, 'TKN', $4, $5)""",
        chain_id,
        address,
        source,
        decimals,
        name,
    )


async def entries(db: asyncpg.Connection) -> set[tuple[Any, ...]]:
    rows = await db.fetch("SELECT chain_id, address, source FROM listed_tokens")
    return {tuple(r) for r in rows}


async def listing(db: asyncpg.Connection, chain_id: int = 1) -> dict[str, list[str]]:
    rows = await db.fetch("SELECT address, listed_by FROM tokens WHERE chain_id = $1", chain_id)
    return {r["address"]: r["listed_by"] for r in rows}


async def add_token(
    db: asyncpg.Connection,
    address: str,
    symbol: str = "OLD",
    *,
    decimals: int = 18,
    chain_id: int = 1,
    listed_by: tuple[str, ...] = (),
) -> None:
    await db.execute(
        """INSERT INTO tokens (chain_id, address, symbol, decimals, listed_by)
           VALUES ($1, $2, $3, $4, $5)""",
        chain_id,
        address,
        symbol,
        decimals,
        list(listed_by),
    )


async def names(db: asyncpg.Connection, chain_id: int = 1) -> dict[str, str | None]:
    rows = await db.fetch("SELECT address, name FROM tokens WHERE chain_id = $1", chain_id)
    return {r["address"]: r["name"] for r in rows}


async def test_sync_stores_the_list_and_adds_no_tokens(
    db: asyncpg.Connection, lists: dict[str, Any]
) -> None:
    lists[str(UNI.url)] = [entry(A, "AAA", 6, name="Token A"), entry(B, "WΕTH 🚀")]

    assert await run_sync(db, [UNI]) is True

    rows = await db.fetch("SELECT * FROM listed_tokens ORDER BY address")
    assert [tuple(r) for r in rows] == [
        (1, A, "uni", "AAA", 6, "Token A"),
        (1, B, "uni", "WTH", 18, None),  # the symbol is made safe
    ]
    assert await db.fetchval("SELECT count(*) FROM tokens") == 0


async def test_sync_updates_the_listing_of_known_tokens(
    db: asyncpg.Connection, lists: dict[str, Any]
) -> None:
    await add_token(db, A, "AAA", listed_by=("manual",))
    await add_token(db, B)
    lists[str(UNI.url)] = [entry(A, "RENAMED")]
    lists[str(CG.url)] = [entry(A), entry(B)]

    assert await run_sync(db, [UNI, CG]) is True

    assert await listing(db) == {A: ["manual", "cg", "uni"], B: ["cg"]}
    assert await db.fetchval("SELECT symbol FROM tokens WHERE address = $1", A) == "AAA"


async def test_sync_does_not_list_a_token_whose_decimals_differ_from_the_database(
    db: asyncpg.Connection, lists: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    await add_token(db, A, decimals=6)
    lists[str(UNI.url)] = [entry(A, decimals=18, name="Impostor")]

    with caplog.at_level(logging.WARNING, logger=token_lists.__name__):
        assert await run_sync(db, [UNI]) is True

    assert await listing(db) == {A: []}
    assert await names(db) == {A: None}
    assert f"uni lists {A} with other decimals than the database" in caplog.text


async def test_sync_is_idempotent(db: asyncpg.Connection, lists: dict[str, Any]) -> None:
    await add_token(db, A)
    lists[str(UNI.url)] = [entry(A), entry(B, "BBB")]

    await run_sync(db, [UNI])
    version = await db.fetchval("SELECT xmin::text FROM tokens WHERE address = $1", A)
    assert await run_sync(db, [UNI]) is True

    assert await entries(db) == {(1, A, "uni"), (1, B, "uni")}
    assert await listing(db) == {A: ["uni"]}
    # an unchanged token is not rewritten
    assert await db.fetchval("SELECT xmin::text FROM tokens WHERE address = $1", A) == version


async def test_token_dropped_from_a_list_loses_only_that_list(
    db: asyncpg.Connection, lists: dict[str, Any]
) -> None:
    for address in (A, B, C):
        await add_entry(db, address)
    await add_token(db, A, listed_by=("manual",))
    await add_token(db, B)
    lists[str(UNI.url)] = [entry(B), entry(C)]

    assert await listing(db) == {A: ["manual", "uni"], B: ["uni"]}
    assert await run_sync(db, [UNI]) is True

    assert await listing(db) == {A: ["manual"], B: ["uni"]}


async def test_list_that_shrank_by_more_than_half_is_not_applied(
    db: asyncpg.Connection, lists: dict[str, Any]
) -> None:
    for address in (A, B, C):
        await add_entry(db, address)
    await add_token(db, B)
    lists[str(UNI.url)] = [entry(A)]  # 1 listed, 3 before: below MIN_KEEP_RATIO

    before = await entries(db)
    assert await run_sync(db, [UNI]) is False

    assert await entries(db) == before
    assert await listing(db) == {B: ["uni"]}


async def test_failed_list_does_not_stop_the_others(
    db: asyncpg.Connection, lists: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    await add_entry(db, A)
    await add_token(db, A)
    await add_token(db, B)
    lists[str(UNI.url)] = aiohttp.ClientError("boom")
    lists[str(CG.url)] = [entry(B)]

    with caplog.at_level(logging.ERROR, logger=token_lists.__name__):
        assert await run_sync(db, [UNI, CG]) is False

    assert await listing(db) == {A: ["uni"], B: ["cg"]}  # a failed fetch keeps the old listing
    assert "uni: token list fetch failed" in caplog.text


async def test_each_chain_gets_its_own_tokens(
    db: asyncpg.Connection, lists: dict[str, Any]
) -> None:
    await add_token(db, A)
    await add_token(db, A, chain_id=BASE, decimals=6)
    lists[str(UNI.url)] = [entry(A), entry(B, chain_id=BASE), entry(C, chain_id=10)]

    assert await run_sync(db, [UNI], 1, BASE) is True

    assert await entries(db) == {(1, A, "uni"), (BASE, B, "uni")}
    assert await listing(db, 1) == {A: ["uni"]}
    assert await listing(db, BASE) == {A: []}


# --- tokens inserted after a sync ---


async def test_inserted_token_takes_its_listing_and_name_from_the_lists(
    db: asyncpg.Connection,
) -> None:
    await add_entry(db, A, "uni", name="Token A")
    await add_entry(db, A, "cg")
    await add_entry(db, A, "other", decimals=6)  # disagrees about decimals: does not count
    await add_entry(db, A, "base", chain_id=BASE)

    await add_token(db, A)

    assert await listing(db) == {A: ["cg", "uni"]}
    assert await names(db) == {A: "Token A"}


async def test_inserted_token_keeps_its_own_name_and_manual_listing(
    db: asyncpg.Connection,
) -> None:
    await add_entry(db, A, name="From the list")
    await db.execute(
        """INSERT INTO tokens (chain_id, address, symbol, decimals, name, listed_by)
           VALUES (1, $1, 'AAA', 18, 'Own name', '{manual,uni}')""",
        A,
    )

    assert await listing(db) == {A: ["manual", "uni"]}
    assert await names(db) == {A: "Own name"}


async def test_inserted_token_outside_the_lists_is_unlisted(db: asyncpg.Connection) -> None:
    await add_entry(db, A, decimals=6)

    await add_token(db, A)  # 18 decimals
    await add_token(db, B)

    assert await listing(db) == {A: [], B: []}


async def test_copy_of_a_listed_symbol_is_suspicious_without_the_real_token(
    db: asyncpg.Connection,
) -> None:
    await add_entry(db, A)  # symbol TKN
    await add_token(db, B, "tkn")
    await add_token(db, C, "OTHER")
    await add_token(db, D, "TKN", chain_id=BASE)

    rows = await db.fetch("SELECT address, suspicious FROM token_trust")

    assert {r["address"]: r["suspicious"] for r in rows} == {B: True, C: False, D: False}


# --- prune ---


async def test_prune_forgets_unused_sources_and_chains_but_keeps_manual(
    db: asyncpg.Connection,
) -> None:
    await add_entry(db, A, "uni")
    await add_entry(db, A, "old")
    await add_entry(db, B, "uni", chain_id=BASE)
    await add_token(db, A, listed_by=("manual",))
    await add_token(db, B, chain_id=BASE)

    await prune(db, {1}, {"uni"})
    await refresh_tokens(db)

    assert await entries(db) == {(1, A, "uni")}
    assert await listing(db) == {A: ["manual", "uni"]}
    assert await listing(db, BASE) == {B: []}


async def test_sync_without_lists_keeps_only_manual_listings(db: asyncpg.Connection) -> None:
    await add_entry(db, A)
    await add_token(db, A)
    await add_token(db, B, listed_by=("manual",))

    assert await run_sync(db, []) is True

    assert await entries(db) == set()
    assert await listing(db) == {A: [], B: ["manual"]}


# --- CLI ---


async def test_cli_accepts_only_known_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        await token_lists.run(["refresh"])

    assert exit_info.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


# --- names ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("Wrapped Ether", "Wrapped Ether"),
        ("Maya Preferred   (MPRD)", "Maya Preferred (MPRD)"),
        ("iShares Euro High Yield (Ondo ", "iShares Euro High Yield (Ondo"),
        ("Bad\x00\x1bName", "BadName"),
        ("Tab\tand\nnewline", "Tab and newline"),
        ("🌻ᔕᒪᑌGᒪOᖇᗪ🌻", "🌻ᔕᒪᑌGᒪOᖇᗪ🌻"),
        ("   ", None),
        ("\x00", None),
        ("N" * 200, "N" * 128),
    ],
)
def test_clean_name(raw: str | None, expected: str | None) -> None:
    assert clean_name(raw) == expected


def test_tokens_by_chain_keeps_cleaned_names() -> None:
    raw = [entry(A, name="  USD   Coin "), entry(B)]

    assert tokens_by_chain(raw, {1}) == {
        1: [ListedToken(A, "TKN", 18, "USD Coin"), ListedToken(B, "TKN", 18, None)]
    }


def test_tokens_by_chain_skips_entries_whose_name_is_not_a_string() -> None:
    assert tokens_by_chain([{**entry(A), "name": 42}], {1}) == {}


async def test_sync_fills_missing_names_and_keeps_existing_ones(
    db: asyncpg.Connection, lists: dict[str, Any]
) -> None:
    await add_token(db, A)
    await add_token(db, B)
    await db.execute("UPDATE tokens SET name = 'Kept' WHERE address = $1", B)
    lists[str(UNI.url)] = [entry(A, name="Filled"), entry(B, name="Ignored")]

    assert await run_sync(db, [UNI]) is True

    assert await names(db) == {A: "Filled", B: "Kept"}


def test_tokens_by_chain_reads_entries_in_the_coingecko_format() -> None:
    """Real lists have extra fields, repeated addresses, empty symbols and odd names."""
    extra = {"logoURI": "https://example.com/logo.png"}
    raw = [
        {**entry(A, "LUMIA", name="Lumia"), **extra},
        {**entry(A.upper().replace("0X", "0x"), "LUMIA", name="Lumia"), **extra},
        {**entry(B, "", name="No symbol"), **extra},
        {**entry(C, "MPRD", 6, name="Maya Preferred   (MPRD)"), **extra},
    ]

    assert tokens_by_chain(raw, {1}) == {
        1: [
            ListedToken(A, "LUMIA", 18, "Lumia"),
            ListedToken(C, "MPRD", 6, "Maya Preferred (MPRD)"),
        ]
    }


async def test_sync_cleans_the_names_of_a_list(
    db: asyncpg.Connection, lists: dict[str, Any]
) -> None:
    """The same function as on insert, for the list and for the tokens that take a name from it."""
    lists[str(UNI.url)] = [entry(A, name="Coin <b>`x`</b> https://evil.example")]
    await add_token(db, A)

    await run_sync(db, [UNI])

    assert await db.fetchval("SELECT name FROM listed_tokens") == "Coin x"
    assert await db.fetchval("SELECT name FROM tokens") == "Coin x"
