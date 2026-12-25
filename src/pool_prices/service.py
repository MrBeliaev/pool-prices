import asyncio
import functools
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from pool_prices.cache import Clock, TTLCache
from pool_prices.chain.registry import ChainContext, ChainRegistry
from pool_prices.chain.stats import chain_scope, record_rpc_call
from pool_prices.dex import v2, v3, v4
from pool_prices.errors import NoRouteError, QuotersFailedError, UnsupportedPairError
from pool_prices.logsafe import describe_error
from pool_prices.models import Dex, DexProtocol, Pool, Quote, Route, Token, TokenTrust, TokenWarning

logger = logging.getLogger(__name__)

Quoter = Callable[
    [ChainContext, Dex, Sequence[Pool], Token, Token, int, int | None], Awaitable[list[Quote]]
]
BlockSource = Callable[[ChainContext], Awaitable[int]]


async def latest_block(ctx: ChainContext) -> int:
    record_rpc_call(ctx.chain_id)
    return int(await ctx.w3.eth.block_number)


async def _quote_v2(
    ctx: ChainContext,
    dex: Dex,
    pools: Sequence[Pool],
    token_in: Token,
    token_out: Token,
    amount_in: int,
    block: int | None,
) -> list[Quote]:
    return await v2.quote_many(
        ctx.w3,
        pools,
        token_in,
        token_out,
        amount_in,
        multicall_address=ctx.multicall_address,
        block_identifier=block,
    )


async def _quote_v3(
    ctx: ChainContext,
    dex: Dex,
    pools: Sequence[Pool],
    token_in: Token,
    token_out: Token,
    amount_in: int,
    block: int | None,
) -> list[Quote]:
    return await v3.quote_many(
        ctx.w3,
        dex,
        pools,
        token_in,
        token_out,
        amount_in,
        block,
        multicall_address=ctx.multicall_address,
    )


async def _quote_v4(
    ctx: ChainContext,
    dex: Dex,
    pools: Sequence[Pool],
    token_in: Token,
    token_out: Token,
    amount_in: int,
    block: int | None,
) -> list[Quote]:
    return await v4.quote_many(
        ctx.w3,
        dex,
        pools,
        token_in,
        token_out,
        amount_in,
        block,
        multicall_address=ctx.multicall_address,
    )


QUOTERS: Mapping[DexProtocol, Quoter] = {
    "uniswap_v2": _quote_v2,
    "uniswap_v3": _quote_v3,
    "uniswap_v4": _quote_v4,
}


class PoolSource(Protocol):
    async def find_pools(self, chain_id: int, token_a: str, token_b: str) -> list[Pool]: ...

    async def get_dexes(self, dex_ids: Sequence[int]) -> dict[int, Dex]: ...

    async def get_intermediates(self, chain_id: int) -> list[str]: ...

    async def get_trust(
        self, chain_id: int, addresses: Sequence[str]
    ) -> Mapping[str, TokenTrust]: ...

    async def ping(self) -> None: ...


@dataclass(frozen=True, slots=True)
class Readiness:
    db: bool
    rpc: Mapping[int, bool]

    @property
    def ok(self) -> bool:
        return self.db and any(self.rpc.values())

    def as_dict(self) -> dict[str, object]:
        return {"db": self.db, "rpc": {str(chain_id): up for chain_id, up in self.rpc.items()}}


@dataclass(frozen=True, slots=True)
class PriceResult:
    best: Quote
    alternatives: tuple[Quote, ...]
    block: int | None = None
    warnings: tuple[TokenWarning, ...] = ()

    @property
    def all(self) -> tuple[Quote, ...]:
        return (self.best, *self.alternatives)


@dataclass(frozen=True, slots=True)
class RouteResult:
    best: Route
    alternatives: tuple[Route, ...]
    block: int | None = None
    warnings: tuple[TokenWarning, ...] = ()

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


def trust_warning(
    token: Token, trust: TokenTrust | None, *, priced: bool = True
) -> TokenWarning | None:
    """Without a price (`priced=False`) the text must not mention one: the model takes
    "do not rely on this price" as a reason not to ask for it."""
    if trust is not None and trust.suspicious:
        return TokenWarning(
            code="suspicious",
            address=token.address,
            message=(
                f"{token.symbol} ({token.address}) looks like a fake: it is on no trusted token "
                "list and copies a known token or hides characters in its symbol."
                + (" Do not rely on this price." if priced else "")
            ),
        )
    if trust is None or not trust.listed:
        return TokenWarning(
            code="unlisted",
            address=token.address,
            message=(
                f"{token.symbol} ({token.address}) is on no trusted token list."
                + (" Check the address before relying on this price." if priced else "")
            ),
        )
    return None


class PriceService:
    def __init__(
        self,
        db: PoolSource,
        chains: ChainRegistry,
        quoters: Mapping[DexProtocol, Quoter] = QUOTERS,
        block_source: BlockSource | None = latest_block,
        intermediates_ttl: float = 60.0,
        clock: Clock = time.monotonic,
        ready_timeout: float = 3.0,
    ) -> None:
        self._db = db
        self._chains = chains
        self._quoters = quoters
        self._block_source = block_source
        self._ready_timeout = ready_timeout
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
        ctx = self._chains.get(chain_id)
        block = await self._resolve_block(ctx)

        return await self._quotes(ctx, token_in, token_out, amount_in, block), block

    async def best_quote(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> PriceResult:
        quotes, block = await self.get_quotes_at_block(chain_id, token_in, token_out, amount_in)
        return PriceResult(
            best=quotes[0],
            alternatives=tuple(quotes[1:]),
            block=block,
            warnings=await self._warnings(chain_id, quotes[0].token_in, quotes[0].token_out),
        )

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult:
        self._validate(token_in, token_out, amount_in)
        ctx = self._chains.get(chain_id)
        block = await self._resolve_block(ctx)
        routes = await self._routes(ctx, token_in.lower(), token_out.lower(), amount_in, block)
        return RouteResult(
            best=routes[0],
            alternatives=tuple(routes[1:]),
            block=block,
            warnings=await self._warnings(chain_id, routes[0].token_in, routes[0].token_out),
        )

    async def ready(self) -> Readiness:

        async def probe(check: Callable[[], Awaitable[object]], limit: float, what: str) -> bool:
            try:
                async with asyncio.timeout(limit):
                    await check()
            except Exception as error:
                logger.warning("readiness: %s is down (%s)", what, describe_error(error))
                return False
            return True

        contexts = list(self._chains)
        db_ok, *rpc_ok = await asyncio.gather(
            probe(self._db.ping, self._ready_timeout, "db"),
            *(
                probe(
                    functools.partial(latest_block, ctx),
                    min(self._ready_timeout, ctx.timeout),
                    f"rpc of chain {ctx.chain_id}",
                )
                for ctx in contexts
            ),
        )

        return Readiness(
            db=db_ok,
            rpc={ctx.chain_id: ok for ctx, ok in zip(contexts, rpc_ok, strict=True)},
        )

    async def _warnings(self, chain_id: int, *tokens: Token) -> tuple[TokenWarning, ...]:
        trust = await self._db.get_trust(chain_id, [token.address for token in tokens])
        found = (trust_warning(token, trust.get(token.address)) for token in tokens)
        return tuple(warning for warning in found if warning is not None)

    @staticmethod
    def _validate(token_in: str, token_out: str, amount_in: int) -> None:
        if amount_in <= 0:
            raise ValueError("amount_in must be positive")
        if token_in.lower() == token_out.lower():
            raise UnsupportedPairError("token_in and token_out must be different")

    async def _resolve_block(self, ctx: ChainContext) -> int | None:
        if self._block_source is None:
            return None
        try:
            async with asyncio.timeout(ctx.timeout):
                return await self._block_source(ctx)
        except Exception as error:
            logger.warning(
                "chain %s: could not fetch block number (%s)", ctx.chain_id, describe_error(error)
            )
            raise QuotersFailedError(
                f"chain {ctx.chain_id}: rpc unavailable, could not fetch block number"
            ) from error

    async def _quotes(
        self, ctx: ChainContext, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Quote]:
        pools = await self._db.find_pools(ctx.chain_id, token_in, token_out)
        if not pools:
            raise NoRouteError(f"no pools for {token_in} / {token_out} on chain {ctx.chain_id}")
        token_in_obj = find_token(pools, token_in)
        token_out_obj = find_token(pools, token_out)

        by_dex = await self._group_by_dex(ctx, pools)
        dexes = list(by_dex)
        try:
            with chain_scope(ctx.chain_id):
                async with asyncio.timeout(ctx.timeout):
                    outcomes = await asyncio.gather(
                        *(
                            self._quoters[dex.protocol](
                                ctx,
                                dex,
                                by_dex[dex],
                                token_in_obj,
                                token_out_obj,
                                amount_in,
                                block,
                            )
                            for dex in dexes
                        ),
                        return_exceptions=True,
                    )
        except TimeoutError as error:
            raise QuotersFailedError(
                f"chain {ctx.chain_id}: timed out after {ctx.timeout}s"
            ) from error

        quotes: list[Quote] = []
        errors: list[Exception] = []
        for dex, outcome in zip(dexes, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                if not isinstance(outcome, Exception):
                    raise outcome
                logger.error(
                    "chain %s: quoter for dex %s (%s) failed: %r",
                    ctx.chain_id,
                    dex.id,
                    dex.protocol,
                    describe_error(outcome),
                )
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
        self, ctx: ChainContext, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Quote]:
        try:
            return await self._quotes(ctx, token_in, token_out, amount_in, block)
        except NoRouteError:
            return []

    async def _routes(
        self, ctx: ChainContext, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Route]:
        candidates = await self._intermediates_for(ctx.chain_id)
        intermediates = [x for x in candidates if x not in (token_in, token_out)]
        outcomes = await asyncio.gather(
            self._direct_routes(ctx, token_in, token_out, amount_in, block),
            *(
                self._two_hop_route(ctx, token_in, middle, token_out, amount_in, block)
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
                logger.error(
                    "chain %s: route search failed: %s", ctx.chain_id, describe_error(outcome)
                )
                errors.append(outcome)
            else:
                routes.extend(outcome)
        if not routes:
            if errors:
                raise QuotersFailedError("route search failed") from errors[0]
            raise NoRouteError(f"no route for {token_in} -> {token_out}")

        return sorted(routes, key=route_ranking_key)

    async def _direct_routes(
        self, ctx: ChainContext, token_in: str, token_out: str, amount_in: int, block: int | None
    ) -> list[Route]:
        quotes = await self._quotes_or_empty(ctx, token_in, token_out, amount_in, block)

        return [Route(hops=(quote,)) for quote in quotes]

    async def _two_hop_route(
        self,
        ctx: ChainContext,
        token_in: str,
        middle: str,
        token_out: str,
        amount_in: int,
        block: int | None,
    ) -> list[Route]:
        first_quotes = await self._quotes_or_empty(ctx, token_in, middle, amount_in, block)
        if not first_quotes or first_quotes[0].amount_out == 0:
            return []
        first = first_quotes[0]
        second_quotes = await self._quotes_or_empty(ctx, middle, token_out, first.amount_out, block)
        if not second_quotes:
            return []

        return [Route(hops=(first, second_quotes[0]))]

    async def _group_by_dex(
        self, ctx: ChainContext, pools: Sequence[Pool]
    ) -> dict[Dex, list[Pool]]:
        dexes = await self._db.get_dexes(sorted({pool.dex_id for pool in pools}))
        groups: dict[Dex, list[Pool]] = defaultdict(list)

        for pool in pools:
            dex = dexes.get(pool.dex_id)
            if dex is None:
                logger.warning("pool %s: dex %s not found, skipped", pool.address, pool.dex_id)
            elif dex.chain_id != ctx.chain_id:
                logger.warning(
                    "pool %s: dex %s belongs to chain %s, not %s, skipped",
                    pool.address,
                    dex.id,
                    dex.chain_id,
                    ctx.chain_id,
                )
            elif dex.protocol not in self._quoters:
                logger.info("pool %s: protocol %s not supported yet", pool.address, dex.protocol)
            else:
                groups[dex].append(pool)

        return dict(groups)
