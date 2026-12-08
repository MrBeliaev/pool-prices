import logging

import pytest
from eth_abi.abi import decode, encode

from pool_prices.chain.multicall import CallResult
from pool_prices.chain.node_client import open_web3
from pool_prices.dex import v3
from pool_prices.errors import MisconfiguredDexError
from pool_prices.models import Dex, Pool, Token
from tests.fakechain import FAIL, USDC, WETH, FakeChain, addr

QUOTER = addr(0x900)


def make_dex(quoter: str | None = QUOTER) -> Dex:
    return Dex(
        id=2, name="Uniswap V3", protocol="uniswap_v3", chain_id=1,
        factory_address=addr(0x901), quoter_address=quoter,
    )  # fmt: skip


def quoter_response(amount_out: int) -> bytes:
    return encode(["uint256", "uint160", "uint32", "uint256"], [amount_out, 2**96, 3, 150_000])


def quoter_for(rates: dict[int, int]):  # type: ignore[no-untyped-def]
    """Fake Quoter: amount_out = amount_in * rates[fee] / 10**12; fee missing from rates: revert."""

    def respond(call_data: bytes) -> bytes | object:
        assert call_data[:4] == v3.QUOTE_EXACT_INPUT_SINGLE
        ((_tin, _tout, amount_in, fee, limit),) = decode(
            ["(address,address,uint256,uint24,uint160)"], call_data[4:]
        )
        assert limit == 0
        if fee not in rates:
            return FAIL
        return quoter_response(amount_in * rates[fee] // 10**12)

    return respond


def balances(by_holder: dict[str, int]):  # type: ignore[no-untyped-def]
    def respond(call_data: bytes) -> bytes | object:
        assert call_data[:4] == v3.BALANCE_OF
        (holder,) = decode(["address"], call_data[4:])
        value = by_holder.get(holder)
        return FAIL if value is None else encode(["uint256"], [value])

    return respond


def test_selectors_match_known_values() -> None:
    assert v3.QUOTE_EXACT_INPUT_SINGLE.hex() == "c6a5026a"  # QuoterV2.quoteExactInputSingle
    assert v3.BALANCE_OF.hex() == "70a08231"


def test_build_quote_call_roundtrip() -> None:
    call = v3.build_quote_call(QUOTER, WETH.lower(), USDC.lower(), 10**18, 500)
    assert call.target == QUOTER
    ((tin, tout, amount, fee, limit),) = decode(
        ["(address,address,uint256,uint24,uint160)"], call.call_data[4:]
    )
    assert (tin, tout, amount, fee, limit) == (WETH.lower(), USDC.lower(), 10**18, 500, 0)


@pytest.mark.parametrize(
    "result",
    [CallResult(False, b""), CallResult(True, b""), CallResult(True, b"\x00" * 100)],
)
def test_decode_amount_out_rejects_failed_or_short_data(result: CallResult) -> None:
    assert v3.decode_amount_out(result) is None


def test_decode_amount_out_reads_first_word() -> None:
    assert v3.decode_amount_out(CallResult(True, quoter_response(777))) == 777


async def test_quote_many_returns_quotes_and_skips_bad_pools(
    chain: FakeChain, tokens: tuple[Token, Token, Token], caplog: pytest.LogCaptureFixture
) -> None:
    weth, usdc, _ = tokens
    p500, p3000, p10000, no_balance = addr(1), addr(2), addr(3), addr(4)
    chain.contracts[QUOTER] = quoter_for({500: 1_999_000, 3_000: 1_990_000, 10_000: 0})
    chain.contracts[USDC.lower()] = balances({p500: 5 * 10**12, p3000: 9 * 10**12, p10000: 10**9})
    pools = [
        Pool(address=p500, dex_id=2, tokens=(weth, usdc), fee=500),
        Pool(address=p3000, dex_id=2, tokens=(weth, usdc), fee=3_000),
        Pool(address=p10000, dex_id=2, tokens=(weth, usdc), fee=10_000),
        Pool(address=no_balance, dex_id=2, tokens=(weth, usdc), fee=100),
    ]

    with caplog.at_level(logging.INFO, logger="pool_prices.dex.v3"):
        async with open_web3(chain.url) as w3:
            quotes = await v3.quote_many(w3, make_dex(), pools, weth, usdc, 10**18)

    assert [q.pool.address for q in quotes] == [p500, p3000]
    assert [q.amount_out for q in quotes] == [1_999_000 * 10**6, 1_990_000 * 10**6]
    assert [q.pool_liquidity_out for q in quotes] == [5 * 10**12, 9 * 10**12]
    assert chain.chunk_sizes == [8]
    assert sum("quoter returned nothing" in m for m in caplog.messages) == 2


async def test_quote_many_skips_unrelated_and_v4_pools_without_network(
    chain: FakeChain, tokens: tuple[Token, Token, Token]
) -> None:
    weth, usdc, dai = tokens
    v4_pool = Pool(
        address="0x" + "ab" * 32, dex_id=2, tokens=(weth, usdc), fee=500, tick_spacing=10,
        hooks="0x" + "0" * 40,
    )  # fmt: skip
    pools = [Pool(address=addr(1), dex_id=2, tokens=(weth, dai), fee=500), v4_pool]
    async with open_web3(chain.url) as w3:
        assert await v3.quote_many(w3, make_dex(), pools, weth, usdc, 10**18) == []
    assert chain.chunk_sizes == []


async def test_quote_many_requires_quoter_address(
    chain: FakeChain, tokens: tuple[Token, Token, Token]
) -> None:
    weth, usdc, _ = tokens
    async with open_web3(chain.url) as w3:
        with pytest.raises(MisconfiguredDexError):
            await v3.quote_many(w3, make_dex(quoter=None), [], weth, usdc, 10**18)


async def test_quote_many_pins_block(chain: FakeChain, tokens: tuple[Token, Token, Token]) -> None:
    weth, usdc, _ = tokens
    chain.contracts[QUOTER] = quoter_for({500: 1_999_000})
    chain.contracts[USDC.lower()] = balances({addr(1): 10**12})
    pools = [Pool(address=addr(1), dex_id=2, tokens=(weth, usdc), fee=500)]
    async with open_web3(chain.url) as w3:
        await v3.quote_many(w3, make_dex(), pools, weth, usdc, 10**18, block=12_345)
    assert chain.eth_call_blocks == [hex(12_345)]
