import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Protocol, runtime_checkable

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from web3 import AsyncWeb3

from pool_prices.caching_service import CachingPriceService, PriceProvider
from pool_prices.chain.node_client import open_web3
from pool_prices.config import get_settings
from pool_prices.db import open_db
from pool_prices.errors import NoRouteError, QuotersFailedError, UnsupportedPairError
from pool_prices.models import ADDRESS_PATTERN, UINT256_MAX, Quote, Route, Token, Uint256
from pool_prices.observability import (
    METRICS_CONTENT_TYPE,
    Metrics,
    configure_logging,
    install_middleware,
)
from pool_prices.service import PriceService

logger = logging.getLogger(__name__)


@runtime_checkable
class SupportsReady(Protocol):
    async def ready(self) -> dict[str, bool]: ...


# class QuoteProvider(Protocol):
#     async def best_quote(
#         self, chain_id: int, token_in: str, token_out: str, amount_in: int
#     ) -> PriceResult: ...


class QuoteResponse(BaseModel):
    best: Quote
    alternatives: list[Quote]
    block_number: int | None = None


class RouteResponse(BaseModel):
    token_in: Token
    token_out: Token
    amount_in: Uint256
    amount_out: Uint256
    hops: list[Quote]


class RoutesResponse(BaseModel):
    best: RouteResponse
    alternatives: list[RouteResponse]
    block_number: int | None = None


class ErrorResponse(BaseModel):
    error: str
    detail: str


def route_response(route: Route) -> RouteResponse:
    return RouteResponse(
        token_in=route.token_in,
        token_out=route.token_out,
        amount_in=route.amount_in,
        amount_out=route.amount_out,
        hops=list(route.hops),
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
            async with (
                open_db(settings.database_url) as db,
                open_web3(settings.rpc_url, timeout_seconds=settings.request_timeout_seconds) as w3,
            ):
                service = PriceService(
                    db,
                    w3,
                    total_timeout=settings.request_timeout_seconds,
                    block_source=lambda: _block_number(w3),
                    intermediates_ttl=settings.intermediates_ttl,
                )
                app.state.provider = CachingPriceService(
                    service,
                    ttl=settings.cache_ttl_seconds,
                    on_event=lambda result: metrics.cache_events.labels(result).inc(),
                )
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
        checks = await provider.ready() if isinstance(provider, SupportsReady) else {}
        status = 200 if all(checks.values()) else 503

        return JSONResponse(status_code=status, content={"ready": status == 200, **checks})

    @app.get("/metrics")
    async def metrics_endpoint() -> Response:
        return Response(content=metrics.render(), media_type=METRICS_CONTENT_TYPE)

    @app.get("/v1/quote", response_model=QuoteResponse)
    async def quote(
        provider: Annotated[PriceProvider, Depends(get_provider)],
        chain_id: Annotated[int, Query(gt=0)],
        token_in: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        token_out: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        amount_in: Annotated[str, Query(pattern=r"^[0-9]{1,78}$")],
    ) -> QuoteResponse:
        result = await provider.best_quote(chain_id, token_in, token_out, parse_amount(amount_in))
        return QuoteResponse(
            best=result.best, alternatives=list(result.alternatives), block_number=result.block
        )

    @app.get("/v1/route", response_model=RoutesResponse)
    async def route(
        provider: Annotated[PriceProvider, Depends(get_provider)],
        chain_id: Annotated[int, Query(gt=0)],
        token_in: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        token_out: Annotated[str, Query(pattern=ADDRESS_PATTERN)],
        amount_in: Annotated[str, Query(pattern=r"^[0-9]{1,78}$")],
    ) -> RoutesResponse:
        result = await provider.best_route(chain_id, token_in, token_out, parse_amount(amount_in))
        return RoutesResponse(
            best=route_response(result.best),
            alternatives=[route_response(r) for r in result.alternatives],
            block_number=result.block,
        )

    return app


async def _block_number(w3: AsyncWeb3[Any]) -> int:
    return int(await w3.eth.block_number)
