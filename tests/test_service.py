import logging
from collections.abc import Sequence
from typing import Any

import pytest

from pool_prices.dex.v2 import get_amount_out, quote_from_reserves
from pool_prices.errors import NoRouteError, QuotersFailedError, UnsupportedPairError
from pool_prices.models import Dex, DexProtocol, Pool, Quote, Token
from pool_prices.service import PriceService, Quoter, ranking_key, route_ranking_key

WETH_ADDR = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
USDC_ADDR = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
DAI_ADDR = "0x6B175474E89094C44Da98b954EedeAC495271d0F"
WETH = Token(chain_id=1, address=WETH_ADDR, symbol="WETH", decimals=18)
USDC = Token(chain_id=1, address=USDC_ADDR, symbol="USDC", decimals=6)
DAI = Token(chain_id=1, address=DAI_ADDR, symbol="DAI", decimals=18)


def addr(i: int) -> str:
    return f"0x{i:040x}"


def make_pool(
    i: int, dex_id: int = 1, fee: int = 3_000, tokens: tuple[Token, Token] = (WETH, USDC)
) -> Pool:
    return Pool(address=addr(i), dex_id=dex_id, tokens=tokens, fee=fee)


def make_dex(dex_id: int, protocol: DexProtocol) -> Dex:
    return Dex(
        id=dex_id,
        name=f"dex{dex_id}",
        protocol=protocol,
        chain_id=1,
        factory_address=addr(900 + dex_id),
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
        self.intermediates_error: Exception | None = None
        self.ping_error: Exception | None = None

    async def get_intermediates(self, chain_id: int) -> list[str]:
        self.intermediate_calls.append(chain_id)
        if self.intermediates_error is not None:
            raise self.intermediates_error
        # как настоящий DB.get_intermediates: адреса в нижнем регистре
        return [a.lower() for a in self.intermediates.get(chain_id, [])]

    async def find_pools(self, chain_id: int, token_a: str, token_b: str) -> list[Pool]:
        self.find_calls.append((chain_id, token_a, token_b))
        wanted = {token_a.lower(), token_b.lower()}
        return [p for p in self.pools if wanted <= {t.address for t in p.tokens}]

    async def get_dex(self, dex_id: int) -> Dex | None:
        return self.dexes.get(dex_id)

    async def ping(self) -> None:
        if self.ping_error:
            raise self.ping_error


class Seen:
    def __init__(self) -> None:
        self.calls: list[tuple[int, list[str], int | None]] = []


def fake_quoter(reserves_by_pool: dict[str, tuple[int, int]], seen: Seen | None = None) -> Quoter:
    async def quoter(
        w3: Any,
        dex: Dex,
        pools: Sequence[Pool],
        token_in: Token,
        token_out: Token,
        amount_in: int,
        block: int | None,
    ) -> list[Quote]:
        if seen is not None:
            seen.calls.append((dex.id, [p.address for p in pools], block))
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
    **kwargs: Any,
) -> PriceService:
    """`intermediates` попадают в FakeDb для сети 1, как флаг is_intermediate в базе."""
    db = FakeDb(pools, dexes, {1: list(intermediates)})
    return PriceService(db, w3=None, quoters=quoters, **kwargs)  # type: ignore[arg-type]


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
    assert any("uniswap_v3" in m and "quoter reverted" in m for m in caplog.messages)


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
    svc = PriceService(db, w3=None)  # type: ignore[arg-type]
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
    asked = 0

    async def block_source() -> int:
        nonlocal asked
        asked += 1
        return 123

    svc = service(pools, dexes, {"uniswap_v2": quoter}, block_source=block_source)
    result = await svc.best_quote(1, WETH_ADDR, USDC_ADDR, 10**18)

    assert result.block == 123
    assert [c[2] for c in seen.calls] == [123, 123]
    assert asked == 1


def route_world() -> tuple[list[Pool], list[Dex], dict[str, tuple[int, int]]]:
    """Прямой WETH/USDC плохой. Через DAI: WETH->DAI хорошо, DAI->USDC около 1:1."""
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

    async def block_source() -> int:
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


class FakeEth:
    def __init__(self, fail: bool) -> None:
        self.fail = fail

    @property
    def block_number(self) -> Any:
        async def get() -> int:
            if self.fail:
                raise ConnectionError("rpc down")
            return 1

        return get()


class FakeW3:
    def __init__(self, fail: bool = False) -> None:
        self.eth = FakeEth(fail)


@pytest.mark.parametrize(
    ("db_fails", "rpc_fails", "expected"),
    [
        (False, False, {"db": True, "rpc": True}),
        (True, False, {"db": False, "rpc": True}),
        (False, True, {"db": True, "rpc": False}),
    ],
)
async def test_ready_reports_each_dependency(
    db_fails: bool, rpc_fails: bool, expected: dict[str, bool]
) -> None:
    db = FakeDb([], [])
    if db_fails:
        db.ping_error = ConnectionError("db down")
    svc = PriceService(db, w3=FakeW3(rpc_fails))  # type: ignore[arg-type]
    assert await svc.ready() == expected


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


# --- п. 1.4: промежуточные токены берутся из базы и кэшируются ---


def routing_service(
    db: FakeDb, reserves: dict[str, tuple[int, int]], **kwargs: Any
) -> PriceService:
    return PriceService(db, w3=None, quoters={"uniswap_v2": fake_quoter(reserves)}, **kwargs)  # type: ignore[arg-type]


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

    db.intermediates[1] = [DAI_ADDR]  # флаг поставили в базе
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

    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_route(10, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_route(1, WETH_ADDR, USDC_ADDR, 10**18)
    await svc.best_route(10, WETH_ADDR, USDC_ADDR, 10**18)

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
