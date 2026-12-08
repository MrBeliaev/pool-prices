from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pool_prices.models import Token
from tests.fakechain import DAI, USDC, WETH, FakeChain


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
