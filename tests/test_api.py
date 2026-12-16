from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from pool_prices.api import create_app
from pool_prices.chain.registry import ChainContext, ChainRegistry
from pool_prices.config import MULTICALL_ADDRESS
from pool_prices.dex.v2 import quote_from_reserves
from pool_prices.errors import (
    NoRouteError,
    PoolPricesError,
    QuotersFailedError,
    UnsupportedChainError,
    UnsupportedPairError,
)
from pool_prices.models import Pool, Route, Token, TokenWarning
from pool_prices.observability import Metrics
from pool_prices.service import PriceResult, Readiness, RouteResult

WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
PAIR = "0xB4e16d0168e52d35CaCD2c6185b44281Ec28C9Dc"
T_WETH = Token(chain_id=1, address=WETH, symbol="WETH", decimals=18)
T_USDC = Token(chain_id=1, address=USDC, symbol="USDC", decimals=6)
PARAMS = {"chain_id": "1", "token_in": WETH, "token_out": USDC, "amount_in": str(10**18)}


class FakeProvider:
    def __init__(self, error: PoolPricesError | None = None, ready: Readiness | None = None):
        self.error = error
        self.ready_state = ready or Readiness(db=True, rpc={1: True})
        self.calls: list[tuple[str, int, str, str, int]] = []
        self.warnings: tuple[TokenWarning, ...] = ()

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
        return PriceResult(
            best=self._quote(amount_in),
            alternatives=(),
            block=19_000_000,
            warnings=self.warnings,
        )

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult:
        self.calls.append(("route", chain_id, token_in, token_out, amount_in))
        if self.error is not None:
            raise self.error
        route = Route(hops=(self._quote(amount_in),))
        return RouteResult(
            best=route, alternatives=(route,), block=19_000_000, warnings=self.warnings
        )

    async def ready(self) -> Readiness:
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
async def test_response_has_human_amounts_and_rate(client: httpx.AsyncClient, path: str) -> None:
    best = (await client.get(path, params=PARAMS)).json()["best"]

    assert best["amount_out"] == "1993006486"
    assert best["amount_in_decimals"] == "1"
    assert best["amount_out_decimals"] == best["rate"] == "1993.006486"


@pytest.mark.parametrize("path", ["/v1/quote", "/v1/route"])
async def test_response_carries_token_warnings(
    client: httpx.AsyncClient, provider: FakeProvider, path: str
) -> None:
    assert (await client.get(path, params=PARAMS)).json()["warnings"] == []

    provider.warnings = (TokenWarning(code="suspicious", address=USDC, message="a fake"),)

    assert (await client.get(path, params=PARAMS)).json()["warnings"] == [
        {"code": "suspicious", "address": USDC.lower(), "message": "a fake"}
    ]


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
        (
            UnsupportedChainError("chain 56 is not supported (supported: 1, 8453)"),
            422,
            "unsupported_chain",
        ),
    ],
)
async def test_domain_errors_map_to_http_codes(
    path: str, error: PoolPricesError, status: int, name: str
) -> None:
    async for c in client_for(FakeProvider(error)):
        response = await c.get(path, params=PARAMS)
        assert response.status_code == status
        assert response.json() == {"error": name, "detail": str(error)}


@pytest.mark.parametrize(
    ("report", "status", "body"),
    [
        (
            Readiness(db=True, rpc={1: True, 8453: True}),
            200,
            {"ready": True, "db": True, "rpc": {"1": True, "8453": True}},
        ),
        (
            Readiness(db=True, rpc={1: True, 8453: False}),
            200,
            {"ready": True, "db": True, "rpc": {"1": True, "8453": False}},
        ),
        (
            Readiness(db=True, rpc={1: False, 8453: False}),
            503,
            {"ready": False, "db": True, "rpc": {"1": False, "8453": False}},
        ),
        (
            Readiness(db=False, rpc={1: True}),
            503,
            {"ready": False, "db": False, "rpc": {"1": True}},
        ),
    ],
    ids=["all-up", "one-chain-down", "all-chains-down", "db-down"],
)
async def test_ready_reports_db_and_each_chain(
    report: Readiness, status: int, body: dict[str, object]
) -> None:
    async for c in client_for(FakeProvider(ready=report)):
        response = await c.get("/ready")
        assert (response.status_code, response.json()) == (status, body)


async def test_ready_without_readiness_support_is_200() -> None:
    class Bare:
        async def best_quote(self, *args: object) -> PriceResult:
            raise NotImplementedError

        async def best_route(self, *args: object) -> RouteResult:
            raise NotImplementedError

    async for c in client_for(Bare()):  # type: ignore[arg-type]
        response = await c.get("/ready")
        assert (response.status_code, response.json()) == (200, {"ready": True})


@pytest.mark.parametrize("path", ["/v1/quote", "/v1/route"])
async def test_unknown_chain_is_passed_to_service_and_mapped_to_422(path: str) -> None:
    provider = FakeProvider(UnsupportedChainError("chain 56 is not supported (supported: 1)"))
    async for c in client_for(provider):
        response = await c.get(path, params={**PARAMS, "chain_id": "56"})

        assert response.status_code == 422
        assert response.json() == {
            "error": "unsupported_chain",
            "detail": "chain 56 is not supported (supported: 1)",
        }
    assert provider.calls[0][1] == 56


async def test_metrics_count_requests_by_route_template_and_status() -> None:
    metrics = Metrics()
    async for c in client_for(FakeProvider(), metrics):
        await c.get("/v1/quote", params=PARAMS)
        await c.get("/v1/quote", params={**PARAMS, "amount_in": "0"})
        await c.get("/no/such/page")
        text = (await c.get("/metrics")).text

        # no chain registry in this app: every chain_id is "unknown"
        samples = {
            (x["path"], x["status"], x["chain"]): line
            for x, line in zip(
                series(text, "http_requests_total"),
                [ln for ln in text.splitlines() if ln.startswith("http_requests_total{")],
                strict=True,
            )
        }
        assert samples[("/v1/quote", "200", "unknown")].endswith(" 1.0")
        assert samples[("/v1/quote", "422", "unknown")].endswith(" 1.0")
        assert ("unmatched", "404", "none") in samples
        assert "http_request_duration_seconds_bucket" in text


async def test_request_id_is_echoed_or_generated(client: httpx.AsyncClient) -> None:
    echoed = await client.get("/health", headers={"x-request-id": "abc-123"})
    generated = await client.get("/health")
    assert echoed.headers["x-request-id"] == "abc-123"
    assert len(generated.headers["x-request-id"]) == 16


# --- stage 5: /v1/chains and API docs ---

SECRET_RPC = "https://rpc.example/v2/s3cr3t-api-key"


def chain_registry(*chain_ids: int) -> ChainRegistry:
    fake_w3: Any = object()
    return ChainRegistry(
        ChainContext(
            chain_id=chain_id, w3=fake_w3, multicall_address=MULTICALL_ADDRESS, timeout=5.0
        )
        for chain_id in chain_ids
    )


async def client_with_chains(
    registry: ChainRegistry | None, provider: FakeProvider | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(provider or FakeProvider())
    if registry is not None:
        app.state.chains = registry
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_chains_lists_configured_chains_in_config_order() -> None:
    async for c in client_with_chains(chain_registry(8453, 1, 42161)):
        response = await c.get("/v1/chains")

        assert response.status_code == 200
        assert response.json() == {
            "chains": [{"chain_id": 8453}, {"chain_id": 1}, {"chain_id": 42161}]
        }


async def test_chains_exposes_chain_id_only() -> None:
    async for c in client_with_chains(chain_registry(1)):
        response = await c.get("/v1/chains")

        assert [set(item) for item in response.json()["chains"]] == [{"chain_id"}]
        assert "rpc" not in response.text and "multicall" not in response.text
        assert SECRET_RPC not in response.text


async def test_chains_without_registry_is_empty_list() -> None:
    async for c in client_with_chains(None):
        response = await c.get("/v1/chains")

        assert (response.status_code, response.json()) == (200, {"chains": []})


async def test_chains_does_not_call_the_price_provider() -> None:
    provider = FakeProvider(QuotersFailedError("must not be called"))
    async for c in client_with_chains(chain_registry(1), provider):
        response = await c.get("/v1/chains")

        assert response.status_code == 200
    assert provider.calls == []


async def openapi(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    schema: dict[str, Any] = response.json()
    return schema


@pytest.mark.parametrize("path", ["/v1/quote", "/v1/route"])
async def test_openapi_documents_chain_id_and_error_responses(
    client: httpx.AsyncClient, path: str
) -> None:
    operation = (await openapi(client))["paths"][path]["get"]

    chain_id = next(p for p in operation["parameters"] if p["name"] == "chain_id")
    assert chain_id["required"] is True
    assert "/v1/chains" in chain_id["description"]
    assert chain_id["schema"]["exclusiveMinimum"] == 0

    responses = operation["responses"]
    assert {"200", "404", "422", "502"} <= set(responses)
    for code in ("404", "422", "502"):
        assert responses[code]["description"]
        ref = responses[code]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("/ErrorResponse")
    assert "unsupported chain" in responses["422"]["description"]


async def test_openapi_documents_chains_endpoint(client: httpx.AsyncClient) -> None:
    schema = await openapi(client)

    operation = schema["paths"]["/v1/chains"]["get"]
    ref = operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    model = schema["components"]["schemas"][ref.rsplit("/", 1)[-1]]
    assert list(model["properties"]) == ["chains"]
    item_ref = model["properties"]["chains"]["items"]["$ref"]
    item = schema["components"]["schemas"][item_ref.rsplit("/", 1)[-1]]
    assert list(item["properties"]) == ["chain_id"]
    assert item["properties"]["chain_id"]["type"] == "integer"


async def test_openapi_error_schema_matches_error_bodies(client: httpx.AsyncClient) -> None:
    error_schema = (await openapi(client))["components"]["schemas"]["ErrorResponse"]

    assert set(error_schema["properties"]) == {"error", "detail"}
    assert set(error_schema["required"]) == {"error", "detail"}


# --- stage 7: HTTP metrics per chain ---


def series(text: str, name: str) -> list[dict[str, str]]:
    """Labels of every sample of a metric in Prometheus text format."""
    import re

    found = []
    for line in text.splitlines():
        if line.startswith(name + "{"):
            labels = line[len(name) + 1 : line.index("}")]
            found.append(dict(re.findall(r'(\w+)="([^"]*)"', labels)))
    return found


async def test_http_metrics_are_labelled_with_configured_chain() -> None:
    metrics = Metrics()
    app = create_app(FakeProvider(), metrics)
    app.state.chains = chain_registry(1, 8453)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        await c.get("/v1/quote", params=PARAMS)
        await c.get("/v1/quote", params={**PARAMS, "chain_id": "8453"})
        await c.get("/v1/route", params={**PARAMS, "chain_id": "8453"})
        await c.get("/v1/quote", params={**PARAMS, "chain_id": "56"})
        await c.get("/health")
        text = (await c.get("/metrics")).text

    requests = {(s["path"], s["chain"]): s for s in series(text, "http_requests_total")}
    assert ("/v1/quote", "1") in requests
    assert ("/v1/quote", "8453") in requests
    assert ("/v1/route", "8453") in requests
    assert ("/v1/quote", "unknown") in requests
    assert ("/health", "none") in requests
    assert all(set(s) == {"method", "path", "status", "chain"} for s in requests.values())

    buckets = series(text, "http_request_duration_seconds_bucket")
    assert {(b["path"], b["chain"]) for b in buckets} >= {("/v1/quote", "1"), ("/health", "none")}


async def test_arbitrary_chain_ids_do_not_create_new_series() -> None:
    metrics = Metrics()
    app = create_app(FakeProvider(), metrics)
    app.state.chains = chain_registry(1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        for chain_id in range(2, 52):
            await c.get("/v1/quote", params={**PARAMS, "chain_id": str(chain_id)})
        text = (await c.get("/metrics")).text

    chains = {s["chain"] for s in series(text, "http_requests_total")}
    assert chains == {"unknown"}  # the /metrics request is counted after it renders
