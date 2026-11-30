import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from web3 import AsyncWeb3

from pool_prices.cache import Clock, TTLCache
from pool_prices.dex import v2, v3, v4
from pool_prices.errors import NoRouteError, QuotersFailedError, UnsupportedPairError
from pool_prices.models import Dex, DexProtocol, Pool, Quote, Route, Token

logger = logging.getLogger(__name__)

Quoter = Callable[
    [AsyncWeb3[Any], Dex, Sequence[Pool], Token, Token, int, int | None], Awaitable[list[Quote]]
]


async def _quote_v2(
    w3: AsyncWeb3[Any],
    dex: Dex,
    pools: Sequence[Pool],
    token_in: Token,
    token_out: Token,
    amount_in: int,
    block: int | None,
) -> list[Quote]:
    return await v2.quote_many(w3, pools, token_in, token_out, amount_in, block_identifier=block)


QUOTERS: Mapping[DexProtocol, Quoter] = {
    "uniswap_v2": _quote_v2,
    "uniswap_v3": v3.quote_many,
    "uniswap_v4": v4.quote_many,
}

BlockSource = Callable[[], Awaitable[int]]


class PoolSource(Protocol):
    async def find_pools(self, chain_id: int, token_a: str, token_b: str) -> list[Pool]: ...

    async def get_dex(self, dex_id: int) -> Dex | None: ...

    async def get_intermediates(self, chain_id: int) -> list[str]: ...

    async def ping(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PriceResult:
    best: Quote
    alternatives: tuple[Quote, ...]
    block: int | None = None

    @property
    def all(self) -> tuple[Quote, ...]:
        return (self.best, *self.alternatives)


@dataclass(frozen=True, slots=True)
class RouteResult:
    best: Route
    alternatives: tuple[Route, ...]
    block: int | None = None

    @property
    def all(self) -> tuple[Route, ...]:
        return (self.best, *self.alternatives)


def ranking_key(quote: Quote) -> tuple[int, int, str]:
    return (-quote.amount_out, -quote.pool_liquidity_out, quote.pool.address)


def route_ranking_key(route: Route) -> tuple[int, int, tuple[str, ...]]:
    return (-route.amount_out, len(route.hops), tuple(h.pool.address for h in route.hops))


def find_token(pools: Sequence[Pool], address: str) -> Token:
    wanted = address.lower()
    for pool in pools:
        for token in pool.tokens:
            if token.address == wanted:
                return token
    raise NoRouteError(f"token {address} not found")


class PriceService:
    def __init__(
        self,
        db: PoolSource,
        w3: AsyncWeb3[Any],
        quoters: Mapping[DexProtocol, Quoter] = QUOTERS,
        total_timeout: float = 10.0,
        block_source: BlockSource | None = None,
        intermediates_ttl: int = 60,
        clock: Clock = time.monotonic,
    ) -> None:
        self._db = db
        self._w3 = w3
        self._quoters = quoters
        self._total_timeout = total_timeout
        self._block_source = block_source
        self._intermediates: TTLCache[int, tuple[str, ...]] = TTLCache(
            intermediates_ttl, clock=clock
        )

    async def _intermediates_for(self, chain_id: int) -> tuple[str, ...]:
        cached = self._intermediates.get(chain_id)
        if cached is not None:
            return cached
        try:
            loaded = tuple(a.lower() for a in await self._db.get_intermediates(chain_id))
        except Exception:
            logger.warning("chain_id %s: could not load intermediates", chain_id, exc_info=True)
            return ()
        self._intermediates.set(chain_id, loaded)

        return loaded

    async def get_quotes(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> list[Quote]:
        quotes, _ = await self.get_quotes_at_block(chain_id, token_in, token_out, amount_in)

        return quotes

    async def get_quotes_at_block(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> tuple[list[Quote], int | None]:
        self._validate(token_in, token_out, amount_in)
        block = await self._resolve_block()

        return await self._quotes(chain_id, token_in, token_out, amount_in, block), block

    async def best_quote(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> PriceResult:
        quotes, block = await self.get_quotes_at_block(chain_id, token_in, token_out, amount_in)

        return PriceResult(best=quotes[0], alternatives=tuple(quotes[1:]), block=block)

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult:
        self._validate(token_in, token_out, amount_in)
        block = await self._resolve_block()
        routes = await self._routes(chain_id, token_in.lower(), token_out.lower(), amount_in, block)

        return RouteResult(best=routes[0], alternatives=tuple(routes[1:]), block=block)

    async def ready(self) -> dict[str, bool]:

        async def check(probe: Callable[[], Awaitable[object]]) -> bool:
            try:
                async with asyncio.timeout(3):
                    await probe()
            except Exception:
                logger.exception("readiness probe failed")
                return False
            return True

        async def block_number() -> int:
            return int(await self._w3.eth.block_number)

        db_ok, rpc_ok = await asyncio.gather(check(self._db.ping), check(block_number))

        return {"db": db_ok, "rpc": rpc_ok}

    @staticmethod
    def _validate(token_in: str, token_out: str, amount_in: int) -> None:
        if amount_in <= 0:
            raise ValueError("amount_in must be positive")
        if token_in.lower() == token_out.lower():
            raise UnsupportedPairError("token_in and token_out must be different")

    async def _resolve_block(self) -> int | None:
        return await self._block_source() if self._block_source is not None else None

    async def _quotes(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Quote]:
        pools = await self._db.find_pools(chain_id, token_in, token_out)
        if not pools:
            raise NoRouteError(f"no pools for {token_in} / {token_out} on chain {chain_id}")
        token_in_obj = find_token(pools, token_in)
        token_out_obj = find_token(pools, token_out)

        by_dex = await self._group_by_dex(pools)
        dexes = list(by_dex)
        try:
            async with asyncio.timeout(self._total_timeout):
                outcomes = await asyncio.gather(
                    *(
                        self._quoters[dex.protocol](
                            self._w3,
                            dex,
                            by_dex[dex],
                            token_in_obj,
                            token_out_obj,
                            amount_in,
                            block,
                        )
                        for dex in by_dex
                    ),
                    return_exceptions=True,
                )
        except TimeoutError as error:
            raise QuotersFailedError(f"timed out after {self._total_timeout}s") from error

        quotes: list[Quote] = []
        errors: list[Exception] = []
        for dex, outcome in zip(dexes, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                logger.error("quoter for dex %s (%s) failed: %r", dex.id, dex.protocol, outcome)
                errors.append(outcome)
            else:
                quotes.extend(outcome)

        if not quotes:
            if errors:
                raise QuotersFailedError(
                    f"all quoters failed for {token_in} -> {token_out}"
                ) from errors[0]
            raise NoRouteError(f"no liquidity for {token_in} -> {token_out}")

        return sorted(quotes, key=ranking_key)

    async def _quotes_or_empty(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Quote]:
        try:
            return await self._quotes(chain_id, token_in, token_out, amount_in, block)
        except NoRouteError:
            return []

    async def _routes(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Route]:
        candidates = await self._intermediates_for(chain_id)
        intermediates = [x for x in candidates if x not in (token_in, token_out)]
        outcomes = await asyncio.gather(
            self._direct_routes(chain_id, token_in, token_out, amount_in, block),
            *(
                self._two_hop_route(chain_id, token_in, middle, token_out, amount_in, block)
                for middle in intermediates
            ),
            return_exceptions=True,
        )
        routes: list[Route] = []
        errors: list[Exception] = []
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                logger.error("route search failed: %r", outcome)
                errors.append(outcome)
            else:
                routes.extend(outcome)
        if not routes:
            if errors:
                raise QuotersFailedError("route search failed") from errors[0]
            raise NoRouteError(f"no route for {token_in} -> {token_out}")

        return sorted(routes, key=route_ranking_key)

    async def _direct_routes(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Route]:
        quotes = await self._quotes_or_empty(chain_id, token_in, token_out, amount_in, block)

        return [Route(hops=(quote,)) for quote in quotes]

    async def _two_hop_route(
        self,
        chain_id: int,
        token_in: str,
        middle: str,
        token_out: str,
        amount_in: int,
        block: int | None,
    ) -> list[Route]:
        first_quotes = await self._quotes_or_empty(chain_id, token_in, middle, amount_in, block)
        if not first_quotes or first_quotes[0].amount_out == 0:
            return []
        first = first_quotes[0]
        second_quotes = await self._quotes_or_empty(
            chain_id, middle, token_out, first.amount_out, block
        )
        if not second_quotes:
            return []

        return [Route(hops=(first, second_quotes[0]))]

    async def _group_by_dex(self, pools: Sequence[Pool]) -> dict[Dex, list[Pool]]:
        dex_ids = sorted({pool.dex_id for pool in pools})
        dexes = dict(
            zip(dex_ids, await asyncio.gather(*(self._db.get_dex(i) for i in dex_ids)), strict=True)
        )
        groups: dict[Dex, list[Pool]] = defaultdict(list)

        for pool in pools:
            dex = dexes[pool.dex_id]
            if dex is None:
                logger.warning("pool %s: dex %s not found, skipped", pool.address, pool.dex_id)
            elif dex.protocol not in self._quoters:
                logger.info("pool %s: protocol %s not supported yet", pool.address, dex.protocol)
            else:
                groups[dex].append(pool)

        return dict(groups)
