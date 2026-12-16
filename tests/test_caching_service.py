import asyncio

import pytest

from pool_prices.caching_service import CachingPriceService
from pool_prices.chain.node_client import open_web3
from pool_prices.chain.registry import ChainContext, ChainRegistry
from pool_prices.config import MULTICALL_ADDRESS
from pool_prices.dex.v2 import quote_from_reserves
from pool_prices.models import Route, TokenWarning
from pool_prices.service import PriceResult, PriceService, Readiness, RouteResult
from tests.fakechain import FakeChain, reserves_data
from tests.test_cache import FakeClock
from tests.test_service import RICH, USDC, USDC_ADDR, WETH, WETH_ADDR, FakeDb, make_dex, make_pool


class CountingInner:
    def __init__(self) -> None:
        self.quote_calls = 0
        self.route_calls = 0
        self.ready_calls = 0

    async def best_quote(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> PriceResult:
        self.quote_calls += 1
        await asyncio.sleep(0.01)
        quote = quote_from_reserves(make_pool(1), WETH, USDC, amount_in, RICH)
        return PriceResult(best=quote, alternatives=())

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult:
        self.route_calls += 1
        quote = quote_from_reserves(make_pool(1), WETH, USDC, amount_in, RICH)
        return RouteResult(best=Route(hops=(quote,)), alternatives=())

    async def ready(self) -> Readiness:
        self.ready_calls += 1
        return Readiness(db=True, rpc={1: self.ready_calls == 1})


async def test_repeated_request_is_served_from_cache_until_ttl_expires() -> None:
    inner, clock = CountingInner(), FakeClock()
    events: list[str] = []
    svc = CachingPriceService(inner, ttl=3, on_event=events.append, clock=clock)

    first = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)
    second = await svc.best_quote(1, WETH_ADDR.lower(), USDC_ADDR.lower(), 10**18)
    clock.now = 3.0
    await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert first is second
    assert inner.quote_calls == 2 and events == ["miss", "hit", "miss"]


async def test_different_amounts_and_kinds_do_not_collide() -> None:
    inner = CountingInner()
    svc = CachingPriceService(inner, ttl=3)
    await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 2 * 10**18)
    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert (inner.quote_calls, inner.route_calls) == (2, 1)


async def test_ready_is_passed_through_and_never_cached() -> None:
    inner = CountingInner()
    svc = CachingPriceService(inner, ttl=3)

    assert await svc.ready() == Readiness(db=True, rpc={1: True})
    assert await svc.ready() == Readiness(db=True, rpc={1: False})
    assert inner.ready_calls == 2


async def test_same_request_on_different_chains_is_cached_separately() -> None:
    inner = CountingInner()
    svc = CachingPriceService(inner, ttl=3)

    await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_quote(8453, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert inner.quote_calls == 2


async def test_errors_are_not_cached() -> None:
    from pool_prices.errors import UnsupportedChainError

    class Failing(CountingInner):
        async def best_quote(
            self, chain_id: int, token_in: str, token_out: str, amount_in: int
        ) -> PriceResult:
            self.quote_calls += 1
            raise UnsupportedChainError(f"chain {chain_id} is not supported")

    inner = Failing()
    svc = CachingPriceService(inner, ttl=3)
    for _ in range(2):
        with pytest.raises(UnsupportedChainError):
            await svc.best_quote(56, WETH_ADDR, USDC_ADDR, 10**18)

    assert inner.quote_calls == 2


async def test_hundred_identical_requests_cause_one_rpc_call(chain: FakeChain) -> None:
    """End-to-end: cache, single-flight, service, Multicall3 and a fake chain."""
    pool = make_pool(1)
    chain.contracts[pool.address] = reserves_data(*RICH)
    chain.delay = 0.05
    events: list[str] = []
    async with open_web3(chain.url) as w3:
        ctx = ChainContext(chain_id=1, w3=w3, multicall_address=MULTICALL_ADDRESS, timeout=10.0)
        service = PriceService(FakeDb([pool], [make_dex(1, "uniswap_v2")]), ChainRegistry([ctx]))
        svc = CachingPriceService(service, ttl=3, on_event=events.append)

        results = await asyncio.gather(
            *(svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18) for _ in range(100))
        )
        await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert len({id(r) for r in results}) == 1
    assert chain.rpc_calls == 1
    assert events.count("miss") == 1 and events.count("shared") == 99 and events.count("hit") == 1


async def test_warnings_are_cached_with_the_result() -> None:
    warning = TokenWarning(code="unlisted", address=USDC_ADDR, message="check the address")

    class WithWarning(CountingInner):
        async def best_quote(
            self, chain_id: int, token_in: str, token_out: str, amount_in: int
        ) -> PriceResult:
            result = await super().best_quote(chain_id, token_in, token_out, amount_in)
            return PriceResult(best=result.best, alternatives=(), warnings=(warning,))

    inner = WithWarning()
    svc = CachingPriceService(inner, ttl=3)

    shared = await asyncio.gather(
        *(svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18) for _ in range(5))
    )
    cached = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert all(r.warnings == (warning,) for r in [*shared, cached])
    assert inner.quote_calls == 1
