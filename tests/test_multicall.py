import logging
from typing import Any

import pytest
from web3.exceptions import Web3Exception

from pool_prices.chain.multicall import (
    Call,
    CallResult,
    aggregate3,
    selector,
)
from pool_prices.chain.node_client import open_web3
from pool_prices.dex.v2 import (
    GET_RESERVES_SELECTOR,
    decode_reserves,
    fetch_reserves_many,
    get_amount_out,
    quote_many,
)
from pool_prices.models import Dex, Pool, Token
from tests.fakechain import FAIL, FakeChain, addr, reserves_data

V2_DEX = Dex(
    id=1,
    chain_id=1,
    name="Uniswap V2",
    protocol="uniswap_v2",
    factory_address=addr(900),
    fee=3_000,
)


def test_selectors_match_known_values() -> None:
    assert selector("getReserves()").hex() == "0902f1ac"
    assert selector("aggregate3((address,bool,bytes)[])").hex() == "82ad56cb"


def test_decode_reserves_returns_none_for_empty_or_short_data() -> None:
    assert decode_reserves(b"") is None
    assert decode_reserves(b"\x00" * 95) is None
    assert decode_reserves(reserves_data(5, 7)) == (5, 7)


async def test_aggregate3_keeps_order_across_chunks_and_limits_concurrency(
    chain: FakeChain,
) -> None:
    chain.delay = 0.05
    for i in range(10):
        chain.contracts[addr(i)] = i.to_bytes(32, "big")
    calls = [Call(target=addr(i), call_data=GET_RESERVES_SELECTOR) for i in range(10)]

    async with open_web3(chain.url) as w3:
        results = await aggregate3(w3, calls, chunk_size=3, max_concurrent=2)

    assert [int.from_bytes(r.return_data, "big") for r in results] == list(range(10))
    assert sorted(chain.chunk_sizes) == [1, 3, 3, 3]
    assert chain.max_active == 2
    assert chain.seen_call_data == {GET_RESERVES_SELECTOR}


async def test_aggregate3_reports_failed_and_empty_calls(chain: FakeChain) -> None:
    chain.contracts[addr(1)] = b"ok"
    chain.contracts[addr(2)] = FAIL
    calls = [Call(addr(i), b"\x01\x02\x03\x04") for i in (1, 2, 3)]

    async with open_web3(chain.url) as w3:
        results = await aggregate3(w3, calls)

    assert results == [
        CallResult(True, b"ok"),
        CallResult(False, b""),
        CallResult(True, b""),
    ]


async def test_aggregate3_sends_one_request_and_never_asks_for_the_chain_id(
    chain: FakeChain,
) -> None:
    async with open_web3(chain.url) as w3:
        await aggregate3(w3, [Call(addr(1), b"")])
        await aggregate3(w3, [Call(addr(1), b"")], block_identifier=77)

    assert chain.methods == ["eth_call", "eth_call"]
    assert chain.eth_call_blocks == ["latest", hex(77)]


async def test_aggregate3_without_calls_makes_no_request(chain: FakeChain) -> None:
    async with open_web3(chain.url) as w3:
        assert await aggregate3(w3, []) == []
    assert chain.chunk_sizes == []


@pytest.mark.parametrize("kwargs", [{"chunk_size": 0}, {"max_concurrent": 0}])
async def test_aggregate3_rejects_invalid_limits(chain: FakeChain, kwargs: dict[str, Any]) -> None:
    async with open_web3(chain.url) as w3:
        with pytest.raises(ValueError):
            await aggregate3(w3, [Call(addr(1), b"")], **kwargs)


async def test_aggregate3_propagates_rpc_errors(chain: FakeChain) -> None:
    chain.fail_requests = True
    async with open_web3(chain.url) as w3:
        with pytest.raises(Web3Exception):
            await aggregate3(w3, [Call(addr(1), b"")])


async def test_fetch_reserves_many_returns_none_for_unreadable_pairs(chain: FakeChain) -> None:
    chain.contracts[addr(1)] = reserves_data(10, 20)
    chain.contracts[addr(2)] = FAIL
    chain.contracts[addr(4)] = b"\x00" * 10

    async with open_web3(chain.url) as w3:
        reserves = await fetch_reserves_many(w3, [addr(1), addr(2), addr(3), addr(4)])

    assert reserves == [(10, 20), None, None, None]


async def test_quote_many_skips_broken_empty_and_unrelated_pools(
    chain: FakeChain, tokens: tuple[Token, Token, Token], caplog: pytest.LogCaptureFixture
) -> None:
    weth, usdc, dai = tokens
    good1, broken, empty, unrelated, good2 = (addr(i) for i in (1, 2, 3, 4, 5))
    chain.contracts[good1] = reserves_data(2_000_000 * 10**6, 1_000 * 10**18)
    chain.contracts[broken] = FAIL
    chain.contracts[empty] = reserves_data(0, 0)
    chain.contracts[good2] = reserves_data(4_000_000 * 10**6, 2_000 * 10**18)
    pools = [
        Pool(address=good1, dex_id=1, tokens=(weth, usdc), fee=3_000),
        Pool(address=broken, dex_id=1, tokens=(weth, usdc), fee=3_000),
        Pool(address=empty, dex_id=1, tokens=(weth, usdc), fee=3_000),
        Pool(address=unrelated, dex_id=1, tokens=(weth, dai), fee=3_000),  # different pair
        Pool(address=good2, dex_id=3, tokens=(weth, usdc), fee=2_500),
    ]

    with caplog.at_level(logging.INFO, logger="pool_prices.dex.v2"):
        async with open_web3(chain.url) as w3:
            quotes = await quote_many(w3, V2_DEX, pools, weth, usdc, 10**18)

    assert [q.pool.address for q in quotes] == [good1, good2]  # order is preserved
    assert quotes[0].amount_out == get_amount_out(10**18, 1_000 * 10**18, 2_000_000 * 10**6, 3_000)
    assert quotes[1].amount_out == get_amount_out(10**18, 2_000 * 10**18, 4_000_000 * 10**6, 2_500)
    assert chain.chunk_sizes == [4]  # the unrelated pool was never sent to the node
    assert any("could not read reserves" in m and broken in m for m in caplog.messages)
    assert any("empty reserves" in m and empty in m for m in caplog.messages)


async def test_quote_many_with_no_matching_pools_makes_no_request(
    chain: FakeChain, tokens: tuple[Token, Token, Token]
) -> None:
    weth, usdc, dai = tokens
    pools = [Pool(address=addr(1), dex_id=1, tokens=(weth, dai), fee=3_000)]

    async with open_web3(chain.url) as w3:
        assert await quote_many(w3, V2_DEX, pools, weth, usdc, 10**18) == []
    assert chain.chunk_sizes == []


async def test_aggregate3_retries_transient_http_errors(chain: FakeChain) -> None:
    chain.contracts[addr(1)] = b"ok"
    chain.http_failures = [503, 429]  # two failures in a row, the third attempt succeeds
    async with open_web3(chain.url) as w3:
        results = await aggregate3(w3, [Call(addr(1), b"\x01\x02\x03\x04")], retry_attempts=3)
    assert results == [CallResult(True, b"ok")]


async def test_aggregate3_gives_up_after_retry_attempts(chain: FakeChain) -> None:
    chain.http_failures = [503, 503, 503]
    async with open_web3(chain.url) as w3:
        with pytest.raises(Exception, match="503"):
            await aggregate3(w3, [Call(addr(1), b"")], retry_attempts=2)
    assert chain.http_failures == [503]


async def test_aggregate3_does_not_retry_client_errors(chain: FakeChain) -> None:
    chain.http_failures = [401, 401]
    async with open_web3(chain.url) as w3:
        with pytest.raises(Exception, match="401"):
            await aggregate3(w3, [Call(addr(1), b"")], retry_attempts=3)
    assert chain.http_failures == [401]
