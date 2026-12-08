import time
from collections.abc import Awaitable, Callable
from typing import Protocol

from pool_prices.cache import Clock, SingleFlight, TTLCache
from pool_prices.service import PriceResult, Readiness, RouteResult


class PriceProvider(Protocol):
    async def best_quote(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> PriceResult: ...

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult: ...

    async def ready(self) -> Readiness: ...


type Key = tuple[str, int, str, str, int]
CacheEvent = Callable[[str], None]


class CachingPriceService:
    def __init__(
        self,
        inner: PriceProvider,
        ttl: float = 3.0,
        max_size: int = 1024,
        on_event: CacheEvent | None = None,
        clock: Clock = time.monotonic,
        intermediates_ttl: float = 60.0,
    ) -> None:
        self._inner = inner
        self._results: TTLCache[Key, PriceResult | RouteResult] = TTLCache(ttl, max_size, clock)
        self._flight: SingleFlight[Key, PriceResult | RouteResult] = SingleFlight()
        self._on_event = on_event or (lambda _eveny: None)
        self._intermediates: TTLCache[int, tuple[str, ...]] = TTLCache(intermediates_ttl)

    async def best_quote(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> PriceResult:
        key = ("quote", chain_id, token_in.lower(), token_out.lower(), amount_in)
        result = await self._cached(
            key, lambda: self._inner.best_quote(chain_id, token_in, token_out, amount_in)
        )
        assert isinstance(result, PriceResult)

        return result

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult:
        key = ("route", chain_id, token_in.lower(), token_out.lower(), amount_in)
        result = await self._cached(
            key, lambda: self._inner.best_route(chain_id, token_in, token_out, amount_in)
        )
        assert isinstance(result, RouteResult)

        return result

    async def ready(self) -> Readiness:
        return await self._inner.ready()

    async def _cached(
        self, key: Key, func: Callable[[], Awaitable[PriceResult | RouteResult]]
    ) -> PriceResult | RouteResult:
        cached = self._results.get(key)
        if cached is not None:
            self._on_event("hit")
            return cached
        self._on_event("shared" if self._flight.is_running(key) else "miss")
        result = await self._flight.do(key, func)
        self._results.set(key, result)
        return result
