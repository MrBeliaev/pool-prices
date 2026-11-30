from collections.abc import AsyncIterator

import httpx
import pytest

from pool_prices.api import create_app
from pool_prices.dex.v2 import quote_from_reserves
from pool_prices.errors import (
    NoRouteError,
    PoolPricesError,
    QuotersFailedError,
    UnsupportedPairError,
)
from pool_prices.models import Pool, Route, Token
from pool_prices.observability import Metrics
from pool_prices.service import PriceResult, RouteResult

WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
PAIR = "0xB4e16d0168e52d35CaCD2c6185b44281Ec28C9Dc"
T_WETH = Token(chain_id=1, address=WETH, symbol="WETH", decimals=18)
T_USDC = Token(chain_id=1, address=USDC, symbol="USDC", decimals=6)
PARAMS = {"chain_id": "1", "token_in": WETH, "token_out": USDC, "amount_in": str(10**18)}


class FakeProvider:
    def __init__(self, error: PoolPricesError | None = None, ready: dict[str, bool] | None = None):
        self.error = error
        self.ready_state = ready or {"db": True, "rpc": True}
        self.calls: list[tuple[str, int, str, str, int]] = []

    def _quote(self, amount_in: int):  # type: ignore[no-untyped-def]
        pool = Pool(address=PAIR, dex_id=1, tokens=(T_WETH, T_USDC), fee=3_000)
        reserves = (4_000_000 * 10**6, 2_000 * 10**18)
        return quote_from_reserves(pool, T_WETH, T_USDC, amount_in, reserves)

    async def best_quote(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> PriceResult:
        self.calls.append(("quote", chain_id, token_in, token_out, amount_in))
        if self.error is not None:
            raise self.error
        return PriceResult(best=self._quote(amount_in), alternatives=(), block=19_000_000)

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult:
        self.calls.append(("route", chain_id, token_in, token_out, amount_in))
        if self.error is not None:
            raise self.error
        route = Route(hops=(self._quote(amount_in),))
        return RouteResult(best=route, alternatives=(route,), block=19_000_000)

    async def ready(self) -> dict[str, bool]:
        return self.ready_state


async def client_for(
    provider: FakeProvider, metrics: Metrics | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(provider, metrics)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


@pytest.fixture
async def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
async def client(provider: FakeProvider) -> AsyncIterator[httpx.AsyncClient]:
    async for c in client_for(provider):
        yield c


async def test_health(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


async def test_quote_returns_amounts_as_strings_and_block(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    response = await client.get("/v1/quote", params=PARAMS)

    assert response.status_code == 200
    body = response.json()
    assert body["alternatives"] == [] and body["block_number"] == 19_000_000
    assert body["best"]["amount_in"] == str(10**18)
    assert isinstance(body["best"]["amount_out"], str)
    assert int(body["best"]["amount_out"]) > 0
    assert provider.calls == [("quote", 1, WETH, USDC, 10**18)]


async def test_route_returns_hops_and_totals_as_strings(client: httpx.AsyncClient) -> None:
    response = await client.get("/v1/route", params=PARAMS)

    assert response.status_code == 200
    best = response.json()["best"]
    assert best["amount_in"] == str(10**18) and isinstance(best["amount_out"], str)
    assert best["token_in"]["symbol"] == "WETH" and best["token_out"]["symbol"] == "USDC"
    assert len(best["hops"]) == 1 and len(response.json()["alternatives"]) == 1


@pytest.mark.parametrize("path", ["/v1/quote", "/v1/route"])
@pytest.mark.parametrize(
    "override",
    [
        {"amount_in": "0"},
        {"amount_in": "-5"},
        {"amount_in": "1.5"},
        {"amount_in": "1" + "0" * 78},
        {"token_in": "0x123"},
        {"token_out": "USDC"},
        {"chain_id": "0"},
        {"chain_id": "abc"},
    ],
)
async def test_invalid_input_is_rejected_before_service(
    client: httpx.AsyncClient, provider: FakeProvider, path: str, override: dict[str, str]
) -> None:
    response = await client.get(path, params={**PARAMS, **override})
    assert response.status_code == 422
    assert provider.calls == []


@pytest.mark.parametrize("path", ["/v1/quote", "/v1/route"])
@pytest.mark.parametrize(
    ("error", "status", "name"),
    [
        (NoRouteError("no pools"), 404, "no_route"),
        (UnsupportedPairError("same token"), 422, "unsupported_pair"),
        (QuotersFailedError("rpc down"), 502, "upstream_failed"),
    ],
)
async def test_domain_errors_map_to_http_codes(
    path: str, error: PoolPricesError, status: int, name: str
) -> None:
    async for c in client_for(FakeProvider(error)):
        response = await c.get(path, params=PARAMS)
        assert response.status_code == status
        assert response.json() == {"error": name, "detail": str(error)}


async def test_ready_is_200_only_when_all_dependencies_are_up() -> None:
    async for c in client_for(FakeProvider(ready={"db": True, "rpc": True})):
        response = await c.get("/ready")
        assert (response.status_code, response.json()) == (
            200,
            {"ready": True, "db": True, "rpc": True},
        )
    async for c in client_for(FakeProvider(ready={"db": True, "rpc": False})):
        response = await c.get("/ready")
        assert response.status_code == 503 and response.json()["rpc"] is False


async def test_metrics_count_requests_by_route_template_and_status() -> None:
    metrics = Metrics()
    async for c in client_for(FakeProvider(), metrics):
        await c.get("/v1/quote", params=PARAMS)
        await c.get("/v1/quote", params={**PARAMS, "amount_in": "0"})
        await c.get("/no/such/page")
        text = (await c.get("/metrics")).text

    assert 'http_requests_total{method="GET",path="/v1/quote",status="200"} 1.0' in text
    assert 'http_requests_total{method="GET",path="/v1/quote",status="422"} 1.0' in text
    assert 'path="unmatched",status="404"' in text
    assert "http_request_duration_seconds_bucket" in text


async def test_request_id_is_echoed_or_generated(client: httpx.AsyncClient) -> None:
    echoed = await client.get("/health", headers={"x-request-id": "abc-123"})
    generated = await client.get("/health")
    assert echoed.headers["x-request-id"] == "abc-123"
    assert len(generated.headers["x-request-id"]) == 16
