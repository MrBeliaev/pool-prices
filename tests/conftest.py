import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import asyncpg
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pool_prices.config import Settings
from pool_prices.models import Token
from tests.fakechain import DAI, USDC, WETH, FakeChain

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests configure Settings through the environment only, never the local .env file."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture
async def chain() -> AsyncIterator[FakeChain]:
    fake = FakeChain()
    app = web.Application()
    app.router.add_post("/", fake.handle)
    server = TestServer(app)
    await server.start_server()
    fake.url = str(server.make_url("/"))
    try:
        yield fake
    finally:
        await server.close()


@pytest.fixture
def tokens() -> tuple[Token, Token, Token]:
    return (
        Token(chain_id=1, address=WETH, symbol="WETH", decimals=18),
        Token(chain_id=1, address=USDC, symbol="USDC", decimals=6),
        Token(chain_id=1, address=DAI, symbol="DAI", decimals=18),
    )


ChainFactory = Callable[[int], Awaitable[FakeChain]]


@pytest.fixture
async def make_chain() -> AsyncIterator[ChainFactory]:
    """Starts any number of fake RPC servers, each reporting its own chain_id."""
    servers: list[TestServer] = []

    async def start(chain_id: int) -> FakeChain:
        fake = FakeChain()
        fake.chain_id = chain_id
        app = web.Application()
        app.router.add_post("/", fake.handle)
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        fake.url = str(server.make_url("/"))
        return fake

    try:
        yield start
    finally:
        for server in servers:
            await server.close()


Connect = Callable[[str], Awaitable[asyncpg.Connection]]


@pytest.fixture
async def connect() -> AsyncIterator[Connect]:
    """Opens connections to fresh throwaway schemas, each initialised with the given SQL."""
    if TEST_DATABASE_URL is None:
        pytest.skip("TEST_DATABASE_URL is not set")
    admin = await asyncpg.connect(TEST_DATABASE_URL)
    created: list[tuple[str, asyncpg.Connection]] = []

    async def open_schema(sql: str) -> asyncpg.Connection:
        schema = f"pp_test_{uuid.uuid4().hex[:8]}"
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        conn = await asyncpg.connect(TEST_DATABASE_URL, server_settings={"search_path": schema})
        created.append((schema, conn))
        await conn.execute(sql)
        return conn

    try:
        yield open_schema
    finally:
        for schema, conn in created:
            await conn.close()
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
