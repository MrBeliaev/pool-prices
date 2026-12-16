import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Protocol, runtime_checkable

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from pool_prices.caching_service import PriceProvider
from pool_prices.chain.registry import ChainRegistry
from pool_prices.config import get_settings
from pool_prices.errors import (
    NoRouteError,
    QuotersFailedError,
    UnsupportedChainError,
    UnsupportedPairError,
)
from pool_prices.models import (
    ADDRESS_PATTERN,
    UINT256_MAX,
    HumanAmounts,
    Quote,
    Route,
    Token,
    TokenWarning,
    Uint256,
)
from pool_prices.observability import (
    METRICS_CONTENT_TYPE,
    Metrics,
    configure_logging,
    install_middleware,
)
from pool_prices.runtime import open_runtime
from pool_prices.service import PriceResult, Readiness, RouteResult

logger = logging.getLogger(__name__)


@runtime_checkable
class SupportsReady(Protocol):
    async def ready(self) -> Readiness: ...


class QuoteResponse(BaseModel):
    best: Quote
    alternatives: list[Quote]
    block_number: int | None = None
    warnings: list[TokenWarning]


class RouteResponse(HumanAmounts, BaseModel):
    token_in: Token
    token_out: Token
    amount_in: Uint256
    amount_out: Uint256
    hops: list[Quote]


class RoutesResponse(BaseModel):
    best: RouteResponse
    alternatives: list[RouteResponse]
    block_number: int | None = None
    warnings: list[TokenWarning]


class ErrorResponse(BaseModel):
    error: str
    detail: str


class ChainInfo(BaseModel):
    chain_id: int


class ChainResponse(BaseModel):
    chains: list[ChainInfo]


def route_response(route: Route) -> RouteResponse:
    return RouteResponse(
        token_in=route.token_in,
        token_out=route.token_out,
        amount_in=route.amount_in,
        amount_out=route.amount_out,
        hops=list(route.hops),
    )


def quote_response(result: PriceResult) -> QuoteResponse:
    return QuoteResponse(
        best=result.best,
        alternatives=list(result.alternatives),
        block_number=result.block,
        warnings=list(result.warnings),
    )


def routes_response(result: RouteResult) -> RoutesResponse:
    return RoutesResponse(
        best=route_response(result.best),
        alternatives=[route_response(r) for r in result.alternatives],
        block_number=result.block,
        warnings=list(result.warnings),
    )


def get_provider(request: Request) -> PriceProvider:
    provider: PriceProvider = request.app.state.provider
    return provider


def parse_amount(amount_in: str) -> int:
    amount = int(amount_in)
    if not 0 < amount <= UINT256_MAX:
        raise HTTPException(status_code=422, detail="amount_in must be in (0, 2**256)")

    return amount


def create_app(provider: PriceProvider | None = None, metrics: Metrics | None = None) -> FastAPI:
    metrics = metrics or Metrics()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        stop_counting = metrics.start_rpc_counting()
        try:
            if provider is not None:
                yield
                return
            settings = get_settings()
            configure_logging(settings.log_level, json_format=settings.log_json)
            async with open_runtime(
                settings, on_cache_event=lambda result: metrics.cache_events.labels(result).inc()
            ) as runtime:
                app.state.chains = runtime.chains
                app.state.provider = runtime.provider
                yield
        finally:
            stop_counting()

    app = FastAPI(title="pool-prices", version="0.1.0", lifespan=lifespan)
    if provider is not None:
        app.state.provider = provider
    install_middleware(app, metrics)

    def error(status: int, name: str, exc: Exception) -> JSONResponse:
        body = ErrorResponse(error=name, detail=str(exc))
        return JSONResponse(status_code=status, content=body.model_dump())

    @app.exception_handler(NoRouteError)
    async def no_route(_: Request, exc: NoRouteError) -> JSONResponse:
        return error(404, "no_route", exc)

    @app.exception_handler(UnsupportedChainError)
    async def unsupported_chain(_: Request, exc: UnsupportedChainError) -> JSONResponse:
        return error(422, "unsupported_chain", exc)

    @app.exception_handler(UnsupportedPairError)
    async def unsupported(_: Request, exc: UnsupportedPairError) -> JSONResponse:
        return error(422, "unsupported_pair", exc)

    @app.exception_handler(QuotersFailedError)
    async def quoters_failed(_: Request, exc: QuotersFailedError) -> JSONResponse:
        return error(502, "upstream_failed", exc)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(provider: Annotated[PriceProvider, Depends(get_provider)]) -> Response:
        if not isinstance(provider, SupportsReady):
            return JSONResponse(status_code=200, content={"ready": True})
        report = await provider.ready()

        return JSONResponse(
            status_code=200 if report.ok else 503, content={"ready": report.ok, **report.as_dict()}
        )

    @app.get("/metrics")
    async def metrics_endpoint() -> Response:
        return Response(content=metrics.render(), media_type=METRICS_CONTENT_TYPE)

    @app.get("/v1/chains", response_model=ChainResponse)
    async def chains(request: Request) -> ChainResponse:
        registry: ChainRegistry | None = getattr(request.app.state, "chains", None)
        ids = registry.ids() if registry is not None else ()
        return ChainResponse(chains=[ChainInfo(chain_id=chain_id) for chain_id in ids])

    ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
        404: {"model": ErrorResponse, "description": "no pools or liquidity for the pair"},
        422: {"model": ErrorResponse, "description": "unsupported chain or pair, invalid input"},
        502: {"model": ErrorResponse, "description": "RPC of the chain is unavailable"},
    }
    CHAIN_ID_DESCRIPTION = "EVM chain id; supported chains: GET /v1/chains"

    @app.get("/v1/quote", response_model=QuoteResponse, responses=ERROR_RESPONSES)
    async def quote(
        provider: Annotated[PriceProvider, Depends(get_provider)],
        chain_id: Annotated[int, Query(gt=0, description=CHAIN_ID_DESCRIPTION)],
        token_in: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        token_out: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        amount_in: Annotated[str, Query(pattern=r"^[0-9]{1,78}$")],
    ) -> QuoteResponse:
        result = await provider.best_quote(chain_id, token_in, token_out, parse_amount(amount_in))
        return quote_response(result)

    @app.get("/v1/route", response_model=RoutesResponse, responses=ERROR_RESPONSES)
    async def route(
        provider: Annotated[PriceProvider, Depends(get_provider)],
        chain_id: Annotated[int, Query(gt=0, description=CHAIN_ID_DESCRIPTION)],
        token_in: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        token_out: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        amount_in: Annotated[str, Query(pattern=r"^[0-9]{1,78}$")],
    ) -> RoutesResponse:
        result = await provider.best_route(chain_id, token_in, token_out, parse_amount(amount_in))
        return routes_response(result)

    return app
