import json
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
from pool_prices.errors import ChainMismatchError
from tests.conftest import ChainFactory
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
        monkeypatch.setenv(f"{prefix}CHAINS", json.dumps([{"chain_id": 1, "rpc_url": chain.url}]))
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


def sample(metrics: str, name: str, **labels: str) -> float | None:
    """Value of one Prometheus sample, matched by labels in any order."""
    import re

    for line in metrics.splitlines():
        if not line.startswith(name + "{"):
            continue
        found = dict(re.findall(r'(\w+)="([^"]*)"', line[len(name) : line.index("}")]))
        if found == labels:
            return float(line.rsplit(" ", 1)[1])
    return None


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

    ready = await client.get("/ready")
    assert (ready.status_code, ready.json()) == (
        200,
        {"ready": True, "db": True, "rpc": {"1": True}},
    )
    metrics = (await client.get("/metrics")).text
    assert 'quote_cache_events_total{result="hit"} 1.0' in metrics
    counted = sum(m in ("eth_call", "eth_blockNumber") for m in chain.methods)
    assert sample(metrics, "rpc_requests_total", chain="1") == counted
    assert sample(metrics, "rpc_requests_total", chain="unknown") is None
    ok = {"method": "GET", "path": "/v1/quote", "status": "200", "chain": "1"}
    assert sample(metrics, "http_requests_total", **ok) == 2  # first + cached second

    unknown = await client.get("/v1/quote", params={**PARAMS, "token_out": "0x" + "9" * 40})
    assert unknown.status_code == 404

    calls_before = chain.methods.copy()
    other_chain = await client.get("/v1/quote", params={**PARAMS, "chain_id": "56"})
    assert other_chain.status_code == 422
    assert other_chain.json() == {
        "error": "unsupported_chain",
        "detail": "chain 56 is not supported (supported: 1)",
    }
    assert chain.methods == calls_before


async def test_app_does_not_start_when_rpc_belongs_to_another_chain(
    chain: FakeChain, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert DSN is not None
    chain.chain_id = 1
    monkeypatch.setenv("DATABASE_URL", DSN)
    monkeypatch.setenv("CHAINS", json.dumps([{"chain_id": 8453, "rpc_url": chain.url}]))
    get_settings.cache_clear()
    try:
        app = create_app()
        with pytest.raises(ChainMismatchError, match="8453"):
            async with app.router.lifespan_context(app):
                pytest.fail("app must not start with a mismatched chain")
    finally:
        get_settings.cache_clear()

    assert chain.methods == ["eth_chainId"]


# --- stage 5: two chains end to end ---

BASE = 8453
BASE_USDC = "0x" + "1" * 40  # lower than BASE_WETH: token0, like USDC/WETH on mainnet
BASE_WETH = "0x" + "2" * 40
BASE_PAIR = "0x" + "b" * 40
BASE_RESERVES = (6_000_000 * 10**6, 2_000 * 10**18)  # 3000 USDC per WETH


@pytest.fixture
async def two_chain_app(
    make_chain: ChainFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[httpx.AsyncClient, FakeChain, FakeChain]]:
    assert DSN is not None
    mainnet, base = await make_chain(1), await make_chain(BASE)
    mainnet.block_number, base.block_number = 100, 500
    mainnet.contracts[PAIR] = reserves_data(*RESERVES)
    base.contracts[BASE_PAIR] = reserves_data(*BASE_RESERVES)

    schema = f"pp_e2e_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    conn = await asyncpg.connect(DSN, server_settings={"search_path": schema})
    try:
        await conn.execute(SCHEMA_SQL)
        await conn.execute(
            "INSERT INTO dexes (id, name, protocol, chain_id, factory_address, fee) VALUES"
            " (1, 'Uniswap V2', 'uniswap_v2', 1, $1, 3000),"
            " (2, 'Uniswap V2 Base', 'uniswap_v2', $2, $3, 3000)",
            "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f",
            BASE,
            "0x" + "f" * 40,
        )
        await conn.execute(
            "INSERT INTO tokens (id, chain_id, address, symbol, decimals) VALUES"
            " (1, 1, $1, 'WETH', 18), (2, 1, $2, 'USDC', 6),"
            " (3, $3, $4, 'WETH', 18), (4, $3, $5, 'USDC', 6)",
            WETH.lower(),
            USDC.lower(),
            BASE,
            BASE_WETH,
            BASE_USDC,
        )
        await conn.execute(
            "INSERT INTO pools (id, dex_id, address) VALUES (1, 1, $1), (2, 2, $2)",
            PAIR,
            BASE_PAIR,
        )
        await conn.execute(
            "INSERT INTO pool_tokens (pool_id, token_id, position) VALUES"
            " (1, 1, 0), (1, 2, 1), (2, 3, 0), (2, 4, 1)"
        )

        monkeypatch.setenv("DATABASE_URL", f"{DSN}?search_path={schema}")
        monkeypatch.setenv(
            "CHAINS",
            json.dumps(
                [{"chain_id": 1, "rpc_url": mainnet.url}, {"chain_id": BASE, "rpc_url": base.url}]
            ),
        )
        get_settings.cache_clear()

        app = create_app()
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                yield client, mainnet, base
    finally:
        get_settings.cache_clear()
        await conn.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


BASE_PARAMS = {
    "chain_id": str(BASE),
    "token_in": BASE_WETH,
    "token_out": BASE_USDC,
    "amount_in": str(10**18),
}


async def test_each_chain_is_quoted_through_its_own_rpc(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, mainnet, base = two_chain_app

    on_mainnet = await client.get("/v1/quote", params=PARAMS)
    assert on_mainnet.status_code == 200
    assert on_mainnet.json()["best"]["amount_out"] == str(
        get_amount_out(10**18, RESERVES[1], RESERVES[0], 3_000)
    )
    assert on_mainnet.json()["block_number"] == 100
    assert on_mainnet.json()["best"]["token_in"]["chain_id"] == 1
    assert mainnet.rpc_calls == 1 and base.rpc_calls == 0

    on_base = await client.get("/v1/quote", params=BASE_PARAMS)
    assert on_base.status_code == 200
    assert on_base.json()["best"]["amount_out"] == str(
        get_amount_out(10**18, BASE_RESERVES[1], BASE_RESERVES[0], 3_000)
    )
    assert on_base.json()["block_number"] == 500
    assert on_base.json()["best"]["pool"]["address"] == BASE_PAIR
    assert on_base.json()["best"]["token_in"]["chain_id"] == BASE
    assert mainnet.rpc_calls == 1 and base.rpc_calls == 1
    assert base.eth_call_blocks == [hex(500)]


async def test_routes_are_searched_on_their_own_chain(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, mainnet, base = two_chain_app

    route = await client.get("/v1/route", params=BASE_PARAMS)

    assert route.status_code == 200
    assert route.json()["block_number"] == 500
    assert [h["pool"]["address"] for h in route.json()["best"]["hops"]] == [BASE_PAIR]
    assert "eth_call" not in mainnet.methods


async def test_token_of_another_chain_is_not_found(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, mainnet, base = two_chain_app

    response = await client.get("/v1/quote", params={**PARAMS, "chain_id": str(BASE)})

    assert response.status_code == 404
    assert "eth_call" not in mainnet.methods and "eth_call" not in base.methods


async def test_chains_endpoint_lists_both_chains(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, _, _ = two_chain_app

    response = await client.get("/v1/chains")

    assert response.json() == {"chains": [{"chain_id": 1}, {"chain_id": BASE}]}


async def test_unknown_chain_is_rejected_without_touching_any_rpc(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, mainnet, base = two_chain_app
    before = (mainnet.methods.copy(), base.methods.copy())

    response = await client.get("/v1/route", params={**PARAMS, "chain_id": "56"})

    assert response.status_code == 422
    assert response.json() == {
        "error": "unsupported_chain",
        "detail": f"chain 56 is not supported (supported: 1, {BASE})",
    }
    assert (mainnet.methods, base.methods) == before


async def test_one_chain_down_keeps_service_ready_and_other_chain_working(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, mainnet, base = two_chain_app

    ready = await client.get("/ready")
    assert (ready.status_code, ready.json()) == (
        200,
        {"ready": True, "db": True, "rpc": {"1": True, str(BASE): True}},
    )

    base.http_failures = [503] * 100  # Base RPC goes down
    ready = await client.get("/ready")
    assert (ready.status_code, ready.json()) == (
        200,
        {"ready": True, "db": True, "rpc": {"1": True, str(BASE): False}},
    )

    down = await client.get("/v1/quote", params=BASE_PARAMS)
    assert down.status_code == 502
    assert down.json()["error"] == "upstream_failed"
    assert str(BASE) in down.json()["detail"]
    assert base.url not in down.text

    up = await client.get("/v1/quote", params=PARAMS)
    assert up.status_code == 200 and up.json()["block_number"] == 100


async def test_all_chains_down_makes_service_not_ready(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, mainnet, base = two_chain_app
    mainnet.http_failures = [503] * 100
    base.http_failures = [503] * 100

    ready = await client.get("/ready")

    assert ready.status_code == 503
    assert ready.json() == {"ready": False, "db": True, "rpc": {"1": False, str(BASE): False}}


async def test_metrics_count_rpc_and_http_per_chain(
    two_chain_app: tuple[httpx.AsyncClient, FakeChain, FakeChain],
) -> None:
    client, mainnet, base = two_chain_app

    await client.get("/v1/quote", params=PARAMS)
    await client.get("/v1/quote", params=BASE_PARAMS)
    await client.get("/v1/route", params=BASE_PARAMS)
    await client.get("/v1/quote", params={**PARAMS, "chain_id": "56"})
    metrics = (await client.get("/metrics")).text

    def counted(fake: FakeChain) -> float:
        return float(sum(m in ("eth_call", "eth_blockNumber") for m in fake.methods))

    assert sample(metrics, "rpc_requests_total", chain="1") == counted(mainnet)
    assert sample(metrics, "rpc_requests_total", chain=str(BASE)) == counted(base)
    assert counted(mainnet) >= 2 and counted(base) >= 3

    def http(path: str, status: str, chain: str) -> float | None:
        return sample(
            metrics, "http_requests_total", method="GET", path=path, status=status, chain=chain
        )

    assert http("/v1/quote", "200", "1") == 1
    assert http("/v1/quote", "200", str(BASE)) == 1
    assert http("/v1/route", "200", str(BASE)) == 1
    assert http("/v1/quote", "422", "unknown") == 1
