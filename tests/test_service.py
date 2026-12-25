import asyncio
import contextlib
import logging
import time
from collections.abc import Sequence
from typing import Any

import pytest

from pool_prices.chain.registry import ChainContext, ChainRegistry
from pool_prices.config import MULTICALL_ADDRESS
from pool_prices.dex import v2, v3, v4
from pool_prices.dex.v2 import get_amount_out, quote_from_reserves
from pool_prices.errors import (
    NoRouteError,
    QuotersFailedError,
    UnsupportedChainError,
    UnsupportedPairError,
)
from pool_prices.models import Dex, DexProtocol, Pool, Quote, Token, TokenTrust
from pool_prices.service import (
    QUOTERS,
    BlockSource,
    PriceService,
    Quoter,
    Readiness,
    latest_block,
    ranking_key,
    route_ranking_key,
)

WETH_ADDR = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
USDC_ADDR = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
DAI_ADDR = "0x6B175474E89094C44Da98b954EedeAC495271d0F"
WETH = Token(chain_id=1, address=WETH_ADDR, symbol="WETH", decimals=18)
USDC = Token(chain_id=1, address=USDC_ADDR, symbol="USDC", decimals=6)
DAI = Token(chain_id=1, address=DAI_ADDR, symbol="DAI", decimals=18)

BASE = 8453
BASE_WETH_ADDR = "0x" + "4" * 40
BASE_USDC_ADDR = "0x" + "8" * 40
BASE_WETH = Token(chain_id=BASE, address=BASE_WETH_ADDR, symbol="WETH", decimals=18)
BASE_USDC = Token(chain_id=BASE, address=BASE_USDC_ADDR, symbol="USDC", decimals=6)

ZKSYNC_MULTICALL = "0xF9cda624FBC7e059355ce98a31693d299FACd963"
SECRET = "s3cr3t-api-key"
LEAKY_ERROR_TEXT = f"POST https://rpc.example/v2/{SECRET} failed"


def addr(i: int) -> str:
    return f"0x{i:040x}"


def make_pool(
    i: int, dex_id: int = 1, fee: int = 3_000, tokens: tuple[Token, Token] = (WETH, USDC)
) -> Pool:
    return Pool(address=addr(i), dex_id=dex_id, tokens=tokens, fee=fee)


def make_dex(dex_id: int, protocol: DexProtocol, chain_id: int = 1) -> Dex:
    return Dex(
        id=dex_id,
        name=f"dex{dex_id}",
        protocol=protocol,
        chain_id=chain_id,
        factory_address=addr(900 + dex_id),
        quoter_address=None if protocol == "uniswap_v2" else addr(800 + dex_id),
        fee=3_000 if protocol == "uniswap_v2" else None,
    )


class FakeDb:
    def __init__(
        self,
        pools: list[Pool],
        dexes: list[Dex],
        intermediates: dict[int, list[str]] | None = None,
    ) -> None:
        self.pools = pools
        self.dexes = {d.id: d for d in dexes}
        self.intermediates = intermediates or {}
        self.find_calls: list[tuple[int, str, str]] = []
        self.intermediate_calls: list[int] = []
        self.dex_calls: list[list[int]] = []
        self.trust: dict[str, TokenTrust | None] = {}
        self.trust_calls: list[tuple[int, list[str]]] = []
        self.intermediates_error: Exception | None = None
        self.ping_error: Exception | None = None
        self.ping_delay = 0.0

    async def get_intermediates(self, chain_id: int) -> list[str]:
        self.intermediate_calls.append(chain_id)
        if self.intermediates_error is not None:
            raise self.intermediates_error
        # mirrors DB.get_intermediates: addresses are lowercase
        return [a.lower() for a in self.intermediates.get(chain_id, [])]

    async def get_trust(self, chain_id: int, addresses: Sequence[str]) -> dict[str, TokenTrust]:
        """Tokens are listed unless `trust` says otherwise; None means no row in the DB."""
        self.trust_calls.append((chain_id, list(addresses)))
        listed = TokenTrust(listed=True, suspicious=False)
        found = {a: self.trust.get(a, listed) for a in addresses}
        return {a: trust for a, trust in found.items() if trust is not None}

    async def find_pools(self, chain_id: int, token_a: str, token_b: str) -> list[Pool]:
        """Mirrors DB.find_pools: matches tokens of the requested chain only."""
        self.find_calls.append((chain_id, token_a, token_b))
        wanted = {token_a.lower(), token_b.lower()}
        return [
            p
            for p in self.pools
            if wanted <= {t.address for t in p.tokens if t.chain_id == chain_id}
        ]

    async def get_dexes(self, dex_ids: Sequence[int]) -> dict[int, Dex]:
        self.dex_calls.append(list(dex_ids))
        return {i: self.dexes[i] for i in dex_ids if i in self.dexes}

    async def ping(self) -> None:
        await asyncio.sleep(self.ping_delay)
        if self.ping_error:
            raise self.ping_error


class FakeEth:
    def __init__(self, block: int, error: Exception | None, delay: float) -> None:
        self.block = block
        self.error = error
        self.delay = delay
        self.block_calls = 0

    @property
    def block_number(self) -> Any:
        async def get() -> int:
            self.block_calls += 1
            await asyncio.sleep(self.delay)
            if self.error is not None:
                raise self.error
            return self.block

        return get()


class FakeW3:
    def __init__(
        self, block: int = 100, error: Exception | None = None, delay: float = 0.0
    ) -> None:
        self.eth = FakeEth(block, error, delay)


def chain_ctx(
    chain_id: int = 1,
    w3: Any = None,
    multicall_address: str = MULTICALL_ADDRESS,
    timeout: float = 5.0,
) -> ChainContext:
    fake_w3: Any = w3 if w3 is not None else FakeW3()
    return ChainContext(
        chain_id=chain_id, w3=fake_w3, multicall_address=multicall_address, timeout=timeout
    )


def block_calls(ctx: ChainContext) -> int:
    """How many times the chain's (fake) RPC was asked for the block number."""
    fake_w3: Any = ctx.w3
    return int(fake_w3.eth.block_calls)


def registry(*contexts: ChainContext) -> ChainRegistry:
    return ChainRegistry(contexts or (chain_ctx(1), chain_ctx(10)))


class Seen:
    def __init__(self) -> None:
        self.calls: list[tuple[int, list[str], int | None]] = []
        self.contexts: list[ChainContext] = []


def fake_quoter(
    reserves_by_pool: dict[str, tuple[int, int]], seen: Seen | None = None, delay: float = 0.0
) -> Quoter:
    async def quoter(
        ctx: ChainContext,
        dex: Dex,
        pools: Sequence[Pool],
        token_in: Token,
        token_out: Token,
        amount_in: int,
        block: int | None,
    ) -> list[Quote]:
        if seen is not None:
            seen.calls.append((dex.id, [p.address for p in pools], block))
            seen.contexts.append(ctx)
        await asyncio.sleep(delay)
        return [
            quote_from_reserves(p, token_in, token_out, amount_in, reserves_by_pool[p.address])
            for p in pools
            if p.address in reserves_by_pool
        ]

    return quoter


def failing_quoter(error: Exception) -> Quoter:
    async def quoter(*args: Any) -> list[Quote]:
        raise error

    return quoter


RICH = (4_000_000 * 10**6, 2_000 * 10**18)  # 2000 USDC = 1 WETH
POOR = (1_000_000 * 10**6, 1_000 * 10**18)  # 1000 USDC = 1 WETH


def service(
    pools: list[Pool],
    dexes: list[Dex],
    quoters: dict[DexProtocol, Quoter],
    intermediates: Sequence[str] = (),
    *,
    chains: ChainRegistry | None = None,
    block_source: BlockSource | None = None,
    **kwargs: Any,
) -> PriceService:
    """`intermediates` go to FakeDb for chain 1, like the is_intermediate flag in the DB.

    Block pinning is off unless a test asks for it, so fake contexts need no RPC.
    """
    db = FakeDb(pools, dexes, {1: list(intermediates)})
    return PriceService(
        db, chains or registry(), quoters=quoters, block_source=block_source, **kwargs
    )


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_best_quote_picks_highest_amount_out_and_sorts_the_rest() -> None:
    pools = [make_pool(1), make_pool(2), make_pool(3)]
    reserves = {addr(1): POOR, addr(2): RICH, addr(3): (3_000_000 * 10**6, 2_000 * 10**18)}
    seen = Seen()
    svc = service(pools, [make_dex(1, "uniswap_v2")], {"uniswap_v2": fake_quoter(reserves, seen)})

    result = await svc.best_quote(1, WETH_ADDR.lower(), USDC_ADDR, 10**18)

    assert result.best.pool.address == addr(2)
    assert [q.pool.address for q in result.alternatives] == [addr(3), addr(1)]
    amounts = [q.amount_out for q in result.all]
    assert amounts == sorted(amounts, reverse=True)
    assert [c[1] for c in seen.calls] == [[addr(1), addr(2), addr(3)]]


async def test_pools_are_grouped_by_dex_and_routed_to_quoter_of_their_protocol() -> None:
    pools = [make_pool(1, dex_id=1), make_pool(2, dex_id=2), make_pool(3, dex_id=3)]
    dexes = [make_dex(1, "uniswap_v2"), make_dex(2, "uniswap_v3"), make_dex(3, "uniswap_v2")]
    seen = Seen()
    reserves = {addr(1): POOR, addr(3): RICH}
    svc = service(pools, dexes, {"uniswap_v2": fake_quoter(reserves, seen)})

    quotes = await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert sorted((c[0], c[1]) for c in seen.calls) == [(1, [addr(1)]), (3, [addr(3)])]
    assert {q.pool.address for q in quotes} == {addr(1), addr(3)}


async def test_mixed_protocols_are_ranked_together() -> None:
    pools = [make_pool(1, dex_id=1), make_pool(2, dex_id=2, fee=500)]
    dexes = [make_dex(1, "uniswap_v2"), make_dex(2, "uniswap_v3")]
    svc = service(
        pools,
        dexes,
        {
            "uniswap_v2": fake_quoter({addr(1): POOR}),
            "uniswap_v3": fake_quoter({addr(2): RICH}),
        },
    )
    result = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert (result.best.pool.address, result.alternatives[0].pool.address) == (addr(2), addr(1))


async def test_unknown_dex_is_skipped_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    pools = [make_pool(1, dex_id=1), make_pool(2, dex_id=99)]
    svc = service(pools, [make_dex(1, "uniswap_v2")], {"uniswap_v2": fake_quoter({addr(1): RICH})})
    with caplog.at_level(logging.WARNING, logger="pool_prices.service"):
        quotes = await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [q.pool.address for q in quotes] == [addr(1)]
    assert any("dex 99 not found" in m for m in caplog.messages)


async def test_failure_of_one_dex_does_not_hide_other_results(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pools = [make_pool(1, dex_id=1), make_pool(2, dex_id=2)]
    dexes = [make_dex(1, "uniswap_v2"), make_dex(2, "uniswap_v3")]
    svc = service(
        pools,
        dexes,
        {
            "uniswap_v2": fake_quoter({addr(1): RICH}),
            "uniswap_v3": failing_quoter(RuntimeError("quoter reverted")),
        },
    )
    with caplog.at_level(logging.ERROR, logger="pool_prices.service"):
        quotes = await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [q.pool.address for q in quotes] == [addr(1)]
    assert any("uniswap_v3" in m and "RuntimeError" in m for m in caplog.messages)


async def test_all_quoters_failing_raises_with_original_cause() -> None:
    boom = ConnectionError("rpc down")
    svc = service([make_pool(1)], [make_dex(1, "uniswap_v2")], {"uniswap_v2": failing_quoter(boom)})
    with pytest.raises(QuotersFailedError) as info:
        await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert info.value.__cause__ is boom


async def test_no_pools_and_no_liquidity_raise_no_route() -> None:
    with pytest.raises(NoRouteError):
        await service([], [], {}).get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)
    no_liquidity = service(
        [make_pool(1)], [make_dex(1, "uniswap_v2")], {"uniswap_v2": fake_quoter({})}
    )
    with pytest.raises(NoRouteError):
        await no_liquidity.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)


async def test_input_validation_happens_before_any_database_call() -> None:
    db = FakeDb([make_pool(1)], [make_dex(1, "uniswap_v2")])
    svc = PriceService(db, registry())
    with pytest.raises(ValueError):
        await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 0)
    with pytest.raises(UnsupportedPairError):
        await svc.get_quotes(1, WETH_ADDR, WETH_ADDR.lower(), 10**18)
    with pytest.raises(UnsupportedPairError):
        await svc.best_route(1, WETH_ADDR, WETH_ADDR.lower(), 10**18)
    assert db.find_calls == []


def test_ranking_is_deterministic_on_ties() -> None:
    quote_a = quote_from_reserves(make_pool(1), WETH, USDC, 10**18, RICH)
    quote_b = quote_from_reserves(make_pool(2), WETH, USDC, 10**18, RICH)
    assert quote_a.amount_out == quote_b.amount_out
    assert sorted([quote_b, quote_a], key=ranking_key) == [quote_a, quote_b]
    assert sorted([quote_a, quote_b], key=ranking_key) == [quote_a, quote_b]


async def test_all_quoters_receive_the_same_pinned_block() -> None:
    pools = [make_pool(1, dex_id=1), make_pool(2, dex_id=2)]
    dexes = [make_dex(1, "uniswap_v2"), make_dex(2, "uniswap_v2")]
    seen = Seen()
    quoter = fake_quoter({addr(1): POOR, addr(2): RICH}, seen)
    asked: list[int] = []

    async def block_source(ctx: ChainContext) -> int:
        asked.append(ctx.chain_id)
        return 123

    svc = service(pools, dexes, {"uniswap_v2": quoter}, block_source=block_source)
    result = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert result.block == 123
    assert [c[2] for c in seen.calls] == [123, 123]
    assert asked == [1]


def route_world() -> tuple[list[Pool], list[Dex], dict[str, tuple[int, int]]]:
    """Direct WETH/USDC is poor. Via DAI: WETH->DAI is good, DAI->USDC is about 1:1."""
    direct = make_pool(1, tokens=(WETH, USDC))
    weth_dai = make_pool(2, tokens=(WETH, DAI))
    dai_usdc = make_pool(3, tokens=(DAI, USDC))
    reserves = {
        addr(1): POOR,
        addr(2): (3_000_000 * 10**18, 1_500 * 10**18),  # reserve0=DAI, reserve1=WETH: 2000 DAI/WETH
        addr(3): (5_000_000 * 10**18, 5_000_000 * 10**6),  # reserve0=DAI, reserve1=USDC: 1:1
    }
    return [direct, weth_dai, dai_usdc], [make_dex(1, "uniswap_v2")], reserves


async def test_two_hop_route_beats_poor_direct_pool() -> None:
    pools, dexes, reserves = route_world()
    svc = service(
        pools, dexes, {"uniswap_v2": fake_quoter(reserves)}, intermediates=[DAI_ADDR, WETH_ADDR]
    )

    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    hop_dai = quote_from_reserves(pools[1], WETH, DAI, 10**18, reserves[addr(2)])
    hop_usdc = quote_from_reserves(pools[2], DAI, USDC, hop_dai.amount_out, reserves[addr(3)])
    assert [q.pool.address for q in result.best.hops] == [addr(2), addr(3)]
    assert result.best.amount_out == hop_usdc.amount_out
    assert [len(r.hops) for r in result.alternatives] == [1]
    assert result.best.amount_out > result.alternatives[0].amount_out
    assert all(h.token_in != h.token_out for r in result.all for h in r.hops)


async def test_direct_route_wins_when_it_is_better() -> None:
    pools, dexes, reserves = route_world()
    reserves[addr(1)] = (8_000_000 * 10**6, 2_000 * 10**18)
    svc = service(pools, dexes, {"uniswap_v2": fake_quoter(reserves)}, intermediates=[DAI_ADDR])

    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [len(r.hops) for r in result.all] == [1, 2]
    assert result.best.hops[0].pool.address == addr(1)


async def test_without_intermediates_only_direct_routes_are_returned() -> None:
    pools, dexes, reserves = route_world()
    svc = service(pools, dexes, {"uniswap_v2": fake_quoter(reserves)})
    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert [len(r.hops) for r in result.all] == [1]


async def test_route_through_missing_second_hop_is_skipped() -> None:
    pools, dexes, reserves = route_world()
    svc = service(pools[:2], dexes, {"uniswap_v2": fake_quoter(reserves)}, intermediates=[DAI_ADDR])
    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert [len(r.hops) for r in result.all] == [1]


async def test_only_two_hop_route_when_pair_has_no_direct_pool() -> None:
    pools, dexes, reserves = route_world()
    svc = service(pools[1:], dexes, {"uniswap_v2": fake_quoter(reserves)}, intermediates=[DAI_ADDR])
    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert [len(r.hops) for r in result.all] == [2]


async def test_route_errors() -> None:
    pools, dexes, reserves = route_world()
    nothing = service([], [], {}, intermediates=[DAI_ADDR])
    with pytest.raises(NoRouteError):
        await nothing.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    boom = ConnectionError("rpc down")
    broken = service(pools, dexes, {"uniswap_v2": failing_quoter(boom)}, intermediates=[DAI_ADDR])
    with pytest.raises(QuotersFailedError):
        await broken.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)


async def test_routes_share_one_pinned_block() -> None:
    pools, dexes, reserves = route_world()
    seen = Seen()

    async def block_source(ctx: ChainContext) -> int:
        return 777

    svc = service(
        pools,
        dexes,
        {"uniswap_v2": fake_quoter(reserves, seen)},
        intermediates=[DAI_ADDR],
        block_source=block_source,
    )
    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert result.block == 777
    assert {c[2] for c in seen.calls} == {777} and len(seen.calls) == 3


def test_route_ranking_prefers_shorter_route_on_ties() -> None:
    from pool_prices.models import Route

    one = Route(hops=(quote_from_reserves(make_pool(1), WETH, USDC, 10**18, RICH),))
    first = quote_from_reserves(make_pool(2, tokens=(WETH, DAI)), WETH, DAI, 10**18, RICH)
    second = quote_from_reserves(
        make_pool(3, tokens=(DAI, USDC)), DAI, USDC, first.amount_out, RICH
    )
    two = Route(hops=(first, second))
    assert route_ranking_key(one)[1] < route_ranking_key(two)[1]


def test_get_amount_out_is_used_by_fake_quoter_consistently() -> None:
    quote = quote_from_reserves(make_pool(1), WETH, USDC, 10**18, RICH)
    assert quote.amount_out == get_amount_out(10**18, RICH[1], RICH[0], 3_000)


async def test_two_hop_route_uses_best_pool_of_the_first_hop() -> None:
    pools, dexes, reserves = route_world()
    worse_weth_dai = make_pool(4, tokens=(WETH, DAI))
    reserves[addr(4)] = (1_000_000 * 10**18, 1_500 * 10**18)
    svc = service(
        [*pools, worse_weth_dai],
        dexes,
        {"uniswap_v2": fake_quoter(reserves)},
        intermediates=[DAI_ADDR],
    )

    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    two_hop = next(r for r in result.all if len(r.hops) == 2)
    assert two_hop.hops[0].pool.address == addr(2)


# --- intermediate tokens are loaded from the DB and cached ---


def routing_service(
    db: FakeDb, reserves: dict[str, tuple[int, int]], **kwargs: Any
) -> PriceService:
    return PriceService(
        db, registry(), quoters={"uniswap_v2": fake_quoter(reserves)}, block_source=None, **kwargs
    )


async def test_intermediates_are_loaded_from_db_for_requested_chain() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR], 10: [WETH_ADDR]})
    svc = routing_service(db, reserves)

    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.intermediate_calls == [1]
    assert [len(r.hops) for r in result.all] == [2, 1]
    assert result.best.hops[0].token_out == DAI


async def test_intermediates_are_cached_between_route_requests() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR]})
    svc = routing_service(db, reserves)

    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 2 * 10**18)

    assert db.intermediate_calls == [1]


async def test_empty_intermediates_list_is_cached_too() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {})
    svc = routing_service(db, reserves)

    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.intermediate_calls == [1]


async def test_intermediates_cache_expires_after_ttl() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: []})
    clock = FakeClock()
    svc = routing_service(db, reserves, intermediates_ttl=60.0, clock=clock)

    first = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert [len(r.hops) for r in first.all] == [1]

    db.intermediates[1] = [DAI_ADDR]  # flag set in the DB
    clock.now = 59.0
    cached = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert [len(r.hops) for r in cached.all] == [1]

    clock.now = 60.0
    refreshed = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert [len(r.hops) for r in refreshed.all] == [2, 1]
    assert db.intermediate_calls == [1, 1]


async def test_intermediates_are_cached_per_chain() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR], 10: []})
    svc = routing_service(db, reserves)

    for chain_id in (1, 10, 1, 10):
        with contextlib.suppress(NoRouteError):  # chain 10 has no pools in this world
            await svc.best_route(chain_id, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.intermediate_calls == [1, 10]


async def test_zero_ttl_disables_intermediates_cache() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR]})
    svc = routing_service(db, reserves, intermediates_ttl=0)

    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.intermediate_calls == [1, 1]


async def test_intermediates_db_failure_falls_back_to_direct_routes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR]})
    db.intermediates_error = ConnectionError("db down")
    svc = routing_service(db, reserves)

    with caplog.at_level(logging.WARNING, logger="pool_prices.service"):
        result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [len(r.hops) for r in result.all] == [1]
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


async def test_intermediates_db_failure_is_not_cached() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR]})
    db.intermediates_error = ConnectionError("db down")
    svc = routing_service(db, reserves)

    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    db.intermediates_error = None
    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.intermediate_calls == [1, 1]
    assert [len(r.hops) for r in result.all] == [2, 1]


async def test_intermediate_equal_to_route_endpoint_is_skipped() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [WETH_ADDR, USDC_ADDR]})
    svc = routing_service(db, reserves)

    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [len(r.hops) for r in result.all] == [1]


async def test_best_quote_does_not_load_intermediates() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR]})
    svc = routing_service(db, reserves)

    await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.intermediate_calls == []


# --- stage 4: every request is served by the context of its own chain ---


def two_chain_world() -> tuple[FakeDb, ChainContext, ChainContext, dict[str, tuple[int, int]]]:
    """Chain 1 and Base each have their own dex, pool and RPC client."""
    mainnet = chain_ctx(1, FakeW3(block=1_000))
    base = chain_ctx(BASE, FakeW3(block=2_000), multicall_address=ZKSYNC_MULTICALL)
    pools = [
        make_pool(1, dex_id=1, tokens=(WETH, USDC)),
        make_pool(2, dex_id=2, tokens=(BASE_WETH, BASE_USDC)),
    ]
    dexes = [make_dex(1, "uniswap_v2", chain_id=1), make_dex(2, "uniswap_v2", chain_id=BASE)]
    db = FakeDb(pools, dexes, {1: [], BASE: []})
    return db, mainnet, base, {addr(1): POOR, addr(2): RICH}


async def test_request_is_served_by_the_context_of_its_chain() -> None:
    db, mainnet, base, reserves = two_chain_world()
    seen = Seen()
    svc = PriceService(
        db,
        registry(mainnet, base),
        quoters={"uniswap_v2": fake_quoter(reserves, seen)},
        block_source=latest_block,
    )

    result = await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)

    assert result.best.pool.address == addr(2)
    assert result.block == 2_000
    assert [ctx.chain_id for ctx in seen.contexts] == [BASE]
    assert seen.contexts[0].w3 is base.w3
    assert db.find_calls == [(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR)]
    assert block_calls(mainnet) == 0


async def test_quoter_receives_multicall_address_of_its_chain() -> None:
    db, mainnet, base, reserves = two_chain_world()
    seen = Seen()
    svc = PriceService(
        db, registry(mainnet, base), quoters={"uniswap_v2": fake_quoter(reserves, seen)}
    )

    await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)

    assert [ctx.multicall_address for ctx in seen.contexts] == [
        MULTICALL_ADDRESS,
        ZKSYNC_MULTICALL,
    ]


async def test_concurrent_requests_to_different_chains_do_not_mix() -> None:
    db, mainnet, base, reserves = two_chain_world()
    seen = Seen()
    svc = PriceService(
        db,
        registry(mainnet, base),
        quoters={"uniswap_v2": fake_quoter(reserves, seen, delay=0.05)},
    )

    on_mainnet, on_base = await asyncio.gather(
        svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18),
        svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18),
    )

    assert (on_mainnet.block, on_base.block) == (1_000, 2_000)
    assert on_mainnet.best.token_in.chain_id == 1
    assert on_base.best.token_in.chain_id == BASE
    assert sorted(ctx.chain_id for ctx in seen.contexts) == [1, BASE]
    assert block_calls(mainnet) == 1 and block_calls(base) == 1


async def test_route_uses_context_and_intermediates_of_its_chain() -> None:
    db, mainnet, base, reserves = two_chain_world()
    seen = Seen()
    svc = PriceService(
        db, registry(mainnet, base), quoters={"uniswap_v2": fake_quoter(reserves, seen)}
    )

    result = await svc.best_route(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)

    assert result.block == 2_000
    assert db.intermediate_calls == [BASE]
    assert {ctx.chain_id for ctx in seen.contexts} == {BASE}


@pytest.mark.parametrize("method", ["best_quote", "best_route", "get_quotes"])
async def test_unknown_chain_fails_before_any_db_or_rpc_call(method: str) -> None:
    db, mainnet, base, reserves = two_chain_world()
    svc = PriceService(db, registry(mainnet, base), quoters={"uniswap_v2": fake_quoter(reserves)})

    with pytest.raises(UnsupportedChainError, match=r"chain 56 .*supported: 1, 8453"):
        await getattr(svc, method)(56, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.find_calls == []
    assert db.intermediate_calls == []
    assert block_calls(mainnet) == 0 and block_calls(base) == 0


async def test_invalid_input_is_reported_before_unknown_chain() -> None:
    svc = PriceService(FakeDb([], []), registry())

    with pytest.raises(ValueError):
        await svc.best_quote(56, WETH_ADDR, USDC_ADDR, 0)


# --- block pinning ---


async def test_default_block_source_pins_latest_block_of_requested_chain() -> None:
    db, mainnet, base, reserves = two_chain_world()
    svc = PriceService(db, registry(mainnet, base), quoters={"uniswap_v2": fake_quoter(reserves)})

    result = await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)

    assert result.block == 2_000
    assert block_calls(base) == 1


async def test_latest_block_reads_block_number_from_context() -> None:
    assert await latest_block(chain_ctx(1, FakeW3(block=42))) == 42


async def test_block_source_none_disables_pinning() -> None:
    db, mainnet, base, reserves = two_chain_world()
    seen = Seen()
    svc = PriceService(
        db,
        registry(mainnet, base),
        quoters={"uniswap_v2": fake_quoter(reserves, seen)},
        block_source=None,
    )

    result = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert result.block is None
    assert [c[2] for c in seen.calls] == [None]
    assert block_calls(mainnet) == 0


async def test_block_fetch_failure_is_reported_as_upstream_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db, mainnet, base, reserves = two_chain_world()
    boom = ConnectionError(LEAKY_ERROR_TEXT)
    broken_base = chain_ctx(BASE, FakeW3(error=boom))
    svc = PriceService(
        db, registry(mainnet, broken_base), quoters={"uniswap_v2": fake_quoter(reserves)}
    )

    with (
        caplog.at_level(logging.WARNING, logger="pool_prices.service"),
        pytest.raises(QuotersFailedError, match=rf"chain {BASE}") as info,
    ):
        await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)

    assert info.value.__cause__ is boom
    assert SECRET not in str(info.value)
    assert any(f"chain {BASE}" in m and "ConnectionError" in m for m in caplog.messages)
    assert SECRET not in caplog.text
    assert db.find_calls == []


async def test_block_fetch_is_bounded_by_chain_timeout() -> None:
    db, _, _, reserves = two_chain_world()
    hanging = chain_ctx(1, FakeW3(delay=5.0), timeout=0.1)
    svc = PriceService(db, registry(hanging), quoters={"uniswap_v2": fake_quoter(reserves)})

    started = time.perf_counter()
    with pytest.raises(QuotersFailedError, match="chain 1"):
        await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert time.perf_counter() - started < 1.0


# --- per-chain timeout, dex chain check, safe logs ---


async def test_quotes_are_bounded_by_timeout_of_their_chain() -> None:
    db, _, _, reserves = two_chain_world()
    slow = chain_ctx(1, timeout=0.1)
    patient = chain_ctx(BASE, timeout=5.0)
    svc = PriceService(
        db,
        registry(slow, patient),
        quoters={"uniswap_v2": fake_quoter(reserves, delay=0.3)},
        block_source=None,
    )

    started = time.perf_counter()
    with pytest.raises(QuotersFailedError, match=r"chain 1: timed out after 0\.1s"):
        await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)
    assert time.perf_counter() - started < 0.3

    result = await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)
    assert result.best.pool.address == addr(2)


async def test_dex_of_another_chain_is_skipped_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Inconsistent DB row: a chain-1 pool attached to a Base dex must not reach chain 1 RPC."""
    pools = [make_pool(1, dex_id=1), make_pool(2, dex_id=2)]
    dexes = [make_dex(1, "uniswap_v2", chain_id=1), make_dex(2, "uniswap_v2", chain_id=BASE)]
    seen = Seen()
    svc = service(pools, dexes, {"uniswap_v2": fake_quoter({addr(1): POOR, addr(2): RICH}, seen)})

    with caplog.at_level(logging.WARNING, logger="pool_prices.service"):
        quotes = await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [q.pool.address for q in quotes] == [addr(1)]
    assert [c[0] for c in seen.calls] == [1]
    assert any(addr(2) in m and f"chain {BASE}" in m and "not 1" in m for m in caplog.messages)


async def test_failed_quoter_is_logged_without_error_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pools = [make_pool(1, dex_id=1), make_pool(2, dex_id=2)]
    dexes = [make_dex(1, "uniswap_v2"), make_dex(2, "uniswap_v3")]
    svc = service(
        pools,
        dexes,
        {
            "uniswap_v2": fake_quoter({addr(1): RICH}),
            "uniswap_v3": failing_quoter(ConnectionError(LEAKY_ERROR_TEXT)),
        },
    )

    with caplog.at_level(logging.ERROR, logger="pool_prices.service"):
        await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)

    messages = [r.getMessage() for r in caplog.records if r.name == "pool_prices.service"]
    assert any(
        m.startswith("chain 1:") and "dex 2" in m and "uniswap_v3" in m and "ConnectionError" in m
        for m in messages
    )
    assert SECRET not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


async def test_failed_route_search_is_logged_without_error_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pools, dexes, _ = route_world()
    svc = service(
        pools,
        dexes,
        {"uniswap_v2": failing_quoter(ConnectionError(LEAKY_ERROR_TEXT))},
        intermediates=[DAI_ADDR],
    )

    with (
        caplog.at_level(logging.ERROR, logger="pool_prices.service"),
        pytest.raises(QuotersFailedError),
    ):
        await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert any("chain 1: route search failed" in m for m in caplog.messages)
    assert SECRET not in caplog.text


# --- default quoters pass the chain context to the dex modules ---


class Recorder:
    def __init__(self) -> None:
        self.args: tuple[Any, ...] = ()
        self.kwargs: dict[str, Any] = {}

    async def __call__(self, *args: Any, **kwargs: Any) -> list[Quote]:
        self.args, self.kwargs = args, kwargs
        return []


async def test_default_v2_quoter_uses_context_w3_multicall_and_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(v2, "quote_many", recorder)
    ctx = chain_ctx(324, multicall_address=ZKSYNC_MULTICALL)
    pools = [make_pool(1)]

    await QUOTERS["uniswap_v2"](ctx, make_dex(1, "uniswap_v2"), pools, WETH, USDC, 10**18, 77)

    assert recorder.args == (ctx.w3, pools, WETH, USDC, 10**18)
    assert recorder.kwargs == {"multicall_address": ZKSYNC_MULTICALL, "block_identifier": 77}


@pytest.mark.parametrize(
    ("protocol", "module"), [("uniswap_v3", v3), ("uniswap_v4", v4)], ids=["v3", "v4"]
)
async def test_default_v3_v4_quoters_use_context_w3_multicall_and_block(
    monkeypatch: pytest.MonkeyPatch, protocol: DexProtocol, module: Any
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(module, "quote_many", recorder)
    ctx = chain_ctx(324, multicall_address=ZKSYNC_MULTICALL)
    dex = make_dex(2, protocol)
    pools = [make_pool(1, dex_id=2)]

    await QUOTERS[protocol](ctx, dex, pools, WETH, USDC, 10**18, 77)

    assert recorder.args == (ctx.w3, dex, pools, WETH, USDC, 10**18, 77)
    assert recorder.kwargs == {"multicall_address": ZKSYNC_MULTICALL}


# --- readiness ---


@pytest.mark.parametrize(
    ("db", "rpc", "ok"),
    [
        (True, {1: True, BASE: True}, True),
        (True, {1: True, BASE: False}, True),
        (True, {1: False, BASE: False}, False),
        (False, {1: True, BASE: True}, False),
        (True, {}, False),
    ],
    ids=["all-up", "one-chain-down", "all-chains-down", "db-down", "no-chains"],
)
def test_readiness_policy(db: bool, rpc: dict[int, bool], ok: bool) -> None:
    assert Readiness(db=db, rpc=rpc).ok is ok


def test_readiness_as_dict_uses_string_chain_keys_in_order() -> None:
    report = Readiness(db=True, rpc={BASE: False, 1: True})

    assert report.as_dict() == {"db": True, "rpc": {"8453": False, "1": True}}
    assert list(report.as_dict()["rpc"]) == ["8453", "1"]  # type: ignore[call-overload]


async def test_ready_reports_db_and_every_chain() -> None:
    db = FakeDb([], [])
    svc = PriceService(db, registry(chain_ctx(1), chain_ctx(BASE)), block_source=None)

    report = await svc.ready()

    assert report == Readiness(db=True, rpc={1: True, BASE: True})
    assert report.ok


async def test_ready_with_one_chain_down_is_still_ok(caplog: pytest.LogCaptureFixture) -> None:
    down = chain_ctx(BASE, FakeW3(error=ConnectionError(LEAKY_ERROR_TEXT)))
    svc = PriceService(FakeDb([], []), registry(chain_ctx(1), down))

    with caplog.at_level(logging.WARNING, logger="pool_prices.service"):
        report = await svc.ready()

    assert report == Readiness(db=True, rpc={1: True, BASE: False})
    assert report.ok
    assert any(f"chain {BASE}" in m and "ConnectionError" in m for m in caplog.messages)
    assert SECRET not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


async def test_ready_with_db_down_is_not_ok() -> None:
    db = FakeDb([], [])
    db.ping_error = ConnectionError("db down")
    svc = PriceService(db, registry(chain_ctx(1)))

    report = await svc.ready()

    assert report == Readiness(db=False, rpc={1: True})
    assert not report.ok


async def test_ready_with_all_chains_down_is_not_ok() -> None:
    boom = ConnectionError("rpc down")
    svc = PriceService(
        FakeDb([], []),
        registry(chain_ctx(1, FakeW3(error=boom)), chain_ctx(BASE, FakeW3(error=boom))),
    )

    report = await svc.ready()

    assert report == Readiness(db=True, rpc={1: False, BASE: False})
    assert not report.ok


async def test_ready_probes_rpc_even_when_block_pinning_is_off() -> None:
    mainnet = chain_ctx(1)
    svc = PriceService(FakeDb([], []), registry(mainnet), block_source=None)

    await svc.ready()

    assert block_calls(mainnet) == 1


async def test_ready_probes_run_concurrently() -> None:
    db = FakeDb([], [])
    db.ping_delay = 0.3
    contexts = [chain_ctx(i, FakeW3(delay=0.3)) for i in (1, 10, BASE)]
    svc = PriceService(db, registry(*contexts))

    started = time.perf_counter()
    report = await svc.ready()

    assert report.ok
    assert time.perf_counter() - started < 0.6


@pytest.mark.parametrize(
    ("ready_timeout", "chain_timeout"), [(0.1, 5.0), (5.0, 0.1)], ids=["ready", "chain"]
)
async def test_ready_probe_uses_the_shorter_timeout(
    ready_timeout: float, chain_timeout: float
) -> None:
    hanging = chain_ctx(1, FakeW3(delay=5.0), timeout=chain_timeout)
    svc = PriceService(FakeDb([], []), registry(hanging), ready_timeout=ready_timeout)

    started = time.perf_counter()
    report = await svc.ready()

    assert report.rpc == {1: False}
    assert time.perf_counter() - started < 1.0


async def test_ready_db_probe_is_bounded_by_ready_timeout() -> None:
    db = FakeDb([], [])
    db.ping_delay = 5.0
    svc = PriceService(db, registry(chain_ctx(1)), ready_timeout=0.1)

    started = time.perf_counter()
    report = await svc.ready()

    assert report == Readiness(db=False, rpc={1: True})
    assert time.perf_counter() - started < 1.0


# --- stage 6: dexes are loaded in one query ---


async def test_dexes_are_loaded_in_one_query_per_quote_lookup() -> None:
    pools = [make_pool(i, dex_id=i % 3 + 1) for i in range(1, 7)]
    dexes = [make_dex(1, "uniswap_v2"), make_dex(2, "uniswap_v2"), make_dex(3, "uniswap_v2")]
    db = FakeDb(pools, dexes)
    quoter = fake_quoter({addr(i): RICH for i in range(1, 7)})
    svc = PriceService(db, registry(), quoters={"uniswap_v2": quoter}, block_source=None)

    await svc.get_quotes(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert db.dex_calls == [[1, 2, 3]]


async def test_route_loads_dexes_once_per_hop_lookup() -> None:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR]})
    svc = routing_service(db, reserves)

    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    # direct WETH/USDC, then WETH/DAI and DAI/USDC: one dex query per pool lookup
    assert len(db.dex_calls) == len(db.find_calls) == 3
    assert all(ids == [1] for ids in db.dex_calls)


# --- stage 7: RPC calls are attributed to their chain ---


@pytest.fixture
def rpc_labels() -> Any:
    from pool_prices.chain import stats

    labels: list[str] = []
    stats.add_listener(labels.append)
    try:
        yield labels
    finally:
        stats.remove_listener(labels.append)


def counting_quoter(reserves: dict[str, tuple[int, int]], calls: int = 2) -> Quoter:
    """Records RPC calls the way aggregate3 does: no chain id, only the ambient scope."""
    from pool_prices.chain import stats

    inner = fake_quoter(reserves)

    async def quoter(*args: Any) -> list[Quote]:
        for _ in range(calls):
            await asyncio.sleep(0)
            stats.record_rpc_call()
        return await inner(*args)

    return quoter


async def test_quoter_rpc_calls_are_counted_under_the_request_chain(
    rpc_labels: list[str],
) -> None:
    db, mainnet, base, reserves = two_chain_world()
    svc = PriceService(
        db,
        registry(mainnet, base),
        quoters={"uniswap_v2": counting_quoter(reserves)},
        block_source=None,
    )

    await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)

    assert rpc_labels == [str(BASE), str(BASE)]


async def test_block_number_request_is_counted_under_its_chain(rpc_labels: list[str]) -> None:
    db, mainnet, base, reserves = two_chain_world()
    svc = PriceService(
        db, registry(mainnet, base), quoters={"uniswap_v2": counting_quoter(reserves, calls=0)}
    )

    await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)

    assert rpc_labels == [str(BASE)]


async def test_ready_probes_are_counted_per_chain(rpc_labels: list[str]) -> None:
    svc = PriceService(FakeDb([], []), registry(chain_ctx(1), chain_ctx(BASE)))

    await svc.ready()

    assert sorted(rpc_labels) == sorted(["1", str(BASE)])


async def test_concurrent_requests_are_counted_separately(rpc_labels: list[str]) -> None:
    db, mainnet, base, reserves = two_chain_world()
    svc = PriceService(
        db,
        registry(mainnet, base),
        quoters={"uniswap_v2": counting_quoter(reserves, calls=3)},
        block_source=None,
    )

    await asyncio.gather(
        svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18),
        svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18),
    )

    assert sorted(rpc_labels) == ["1"] * 3 + [str(BASE)] * 3


async def test_route_hops_are_counted_under_the_route_chain(rpc_labels: list[str]) -> None:
    pools, dexes, reserves = route_world()
    svc = service(
        pools, dexes, {"uniswap_v2": counting_quoter(reserves, calls=1)}, intermediates=[DAI_ADDR]
    )

    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert rpc_labels == ["1", "1", "1"]


async def test_scope_does_not_leak_after_the_request(rpc_labels: list[str]) -> None:
    from pool_prices.chain import stats

    db, mainnet, base, reserves = two_chain_world()
    svc = PriceService(
        db,
        registry(mainnet, base),
        quoters={"uniswap_v2": counting_quoter(reserves, calls=1)},
        block_source=None,
    )

    await svc.best_quote(BASE, BASE_WETH_ADDR, BASE_USDC_ADDR, 10**18)
    stats.record_rpc_call()

    assert rpc_labels == [str(BASE), "unknown"]


# --- warnings about token_in and token_out ---

SUSPICIOUS = TokenTrust(listed=False, suspicious=True)
UNLISTED = TokenTrust(listed=False, suspicious=False)


def trust_world(**trust: TokenTrust | None) -> tuple[FakeDb, PriceService]:
    pools, dexes, reserves = route_world()
    db = FakeDb(pools, dexes, {1: [DAI_ADDR]})
    tokens = {"weth": WETH, "usdc": USDC, "dai": DAI}
    db.trust = {tokens[name].address: value for name, value in trust.items()}
    return db, routing_service(db, reserves)


async def test_listed_tokens_give_no_warnings() -> None:
    _, svc = trust_world()

    quote = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)
    route = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert quote.warnings == route.warnings == ()


@pytest.mark.parametrize("method", ["best_quote", "best_route"])
async def test_suspicious_token_out_gives_one_strong_warning(method: str) -> None:
    _, svc = trust_world(usdc=SUSPICIOUS)

    result = await getattr(svc, method)(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [(w.code, w.address) for w in result.warnings] == [("suspicious", USDC.address)]
    message = result.warnings[0].message
    assert "USDC" in message and "fake" in message and ". Do not rely on this price." in message


@pytest.mark.parametrize("trust", [UNLISTED, None], ids=["unlisted", "no-row"])
@pytest.mark.parametrize("method", ["best_quote", "best_route"])
async def test_unlisted_token_gives_one_mild_warning(method: str, trust: TokenTrust | None) -> None:
    _, svc = trust_world(usdc=trust)

    result = await getattr(svc, method)(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [(w.code, w.address) for w in result.warnings] == [("unlisted", USDC.address)]
    message = result.warnings[0].message
    assert "fake" not in message and ". Check the address before relying" in message


async def test_warnings_follow_the_order_token_in_then_token_out() -> None:
    _, svc = trust_world(weth=UNLISTED, usdc=SUSPICIOUS)

    result = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert [w.code for w in result.warnings] == ["unlisted", "suspicious"]


async def test_trust_is_read_once_per_route_and_only_for_its_ends() -> None:
    db, svc = trust_world(dai=SUSPICIOUS)

    result = await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert len(result.best.hops) == 2
    assert result.warnings == ()
    assert db.trust_calls == [(1, [WETH.address, USDC.address])]
