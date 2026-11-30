import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import httpx
import pytest

from pool_prices.api import create_app
from pool_prices.config import Settings, get_settings
from pool_prices.dex.v2 import get_amount_out
from tests.fakechain import USDC, WETH, FakeChain, reserves_data

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(DSN is None, reason="TEST_DATABASE_URL is not set")
SCHEMA_SQL = (Path(__file__).parent.parent / "sql" / "schema.sql").read_text()
PAIR = "0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc"
RESERVES = (4_000_000 * 10**6, 2_000 * 10**18)


@pytest.fixture
async def running_app(
    chain: FakeChain, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    assert DSN is not None
    schema = f"pp_e2e_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    conn = await asyncpg.connect(DSN, server_settings={"search_path": schema})
    try:
        await conn.execute(SCHEMA_SQL)
        await conn.execute(
            "INSERT INTO dexes (id, name, protocol, chain_id, factory_address, fee)"
            " VALUES (1, 'Uniswap V2', 'uniswap_v2', 1, $1, 3000)",
            "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f",
        )
        await conn.execute(
            "INSERT INTO tokens (id, chain_id, address, symbol, decimals)"
            " VALUES (1, 1, $1, 'WETH', 18), (2, 1, $2, 'USDC', 6)",
            WETH.lower(),
            USDC.lower(),
        )
        await conn.execute("INSERT INTO pools (id, dex_id, address) VALUES (1, 1, $1)", PAIR)
        await conn.execute("INSERT INTO pool_tokens VALUES (1, 1, 0), (1, 2, 1)")

        chain.contracts[PAIR] = reserves_data(*RESERVES)
        prefix = str(Settings.model_config.get("env_prefix", "")).upper()
        monkeypatch.setenv(f"{prefix}DATABASE_URL", f"{DSN}?search_path={schema}")
        monkeypatch.setenv(f"{prefix}RPC_URL", chain.url)
        get_settings.cache_clear()

        app = create_app()
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                yield client
    finally:
        get_settings.cache_clear()
        await conn.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


PARAMS = {"chain_id": "1", "token_in": WETH, "token_out": USDC, "amount_in": str(10**18)}


async def test_quote_route_cache_ready_and_metrics_work_together(
    running_app: httpx.AsyncClient, chain: FakeChain
) -> None:
    client = running_app
    expected = get_amount_out(10**18, RESERVES[1], RESERVES[0], 3_000)

    first = await client.get("/v1/quote", params=PARAMS)
    rpc_calls_after_first = chain.rpc_calls
    second = await client.get("/v1/quote", params=PARAMS)

    assert first.status_code == 200
    body = first.json()
    assert body["best"]["pool"]["fee"] == 3_000 and body["best"]["amount_out"] == str(expected)
    assert body["block_number"] == chain.block_number
    assert chain.eth_call_blocks[0] == hex(chain.block_number)
    assert second.json() == body and chain.rpc_calls == rpc_calls_after_first
    route = await client.get("/v1/route", params=PARAMS)
    assert route.status_code == 200 and len(route.json()["best"]["hops"]) == 1

    assert (await client.get("/ready")).json() == {"ready": True, "db": True, "rpc": True}
    metrics = (await client.get("/metrics")).text
    assert 'quote_cache_events_total{result="hit"} 1.0' in metrics
    assert f"rpc_requests_total {float(chain.rpc_calls)}" in metrics

    unknown = await client.get("/v1/quote", params={**PARAMS, "token_out": "0x" + "9" * 40})
    assert unknown.status_code == 404
