import logging

import pytest
from eth_abi.abi import decode, encode

from pool_prices.chain.multicall import CallResult
from pool_prices.chain.node_client import open_web3
from pool_prices.dex import v4
from pool_prices.errors import MisconfiguredDexError, UnsupportedPairError
from pool_prices.models import ZERO_ADDRESS, Dex, Pool, Token
from tests.fakechain import USDC, WETH, FakeChain, addr

QUOTER = addr(0xA00)
POOL_ID = "0x" + "ab" * 32
HOOKED_POOL_ID = "0x" + "cd" * 32
HOOK = addr(0xBEEF)


def make_dex(quoter: str | None = QUOTER) -> Dex:
    return Dex(
        id=4, name="Uniswap V4", protocol="uniswap_v4", chain_id=1,
        factory_address=addr(0xA01), quoter_address=quoter,
    )  # fmt: skip


def make_pool(pool_id: str, tokens: tuple[Token, Token], hooks: str = ZERO_ADDRESS) -> Pool:
    return Pool(address=pool_id, dex_id=4, tokens=tokens, fee=500, tick_spacing=10, hooks=hooks)


def decode_params(call_data: bytes):  # type: ignore[no-untyped-def]
    assert call_data[:4] == v4.QUOTE_EXACT_INPUT_SINGLE
    (params,) = decode([v4._PARAMS_TYPE], call_data[4:])
    return params


def test_selector_matches_known_value() -> None:
    assert v4.QUOTE_EXACT_INPUT_SINGLE.hex() == "aa9d21cb"  # V4Quoter.quoteExactInputSingle


def test_pool_key_is_sorted_and_direction_follows_token_in(
    tokens: tuple[Token, Token, Token],
) -> None:
    weth, usdc, _ = tokens
    pool = make_pool(POOL_ID, (weth, usdc))

    sell_weth = decode_params(v4.build_quote_call(QUOTER, pool, weth, usdc, 10**18).call_data)
    sell_usdc = decode_params(v4.build_quote_call(QUOTER, pool, usdc, weth, 10**6).call_data)

    key, zero_for_one, amount, hook_data = sell_weth
    assert key == (USDC.lower(), WETH.lower(), 500, 10, ZERO_ADDRESS)
    assert (zero_for_one, amount, hook_data) == (False, 10**18, b"")
    assert sell_usdc[1] is True


@pytest.mark.parametrize(
    "result", [CallResult(False, b""), CallResult(True, b""), CallResult(True, b"\x00" * 40)]
)
def test_decode_amount_out_rejects_bad_results(result: CallResult) -> None:
    assert v4.decode_amount_out(result) is None


async def test_quote_many_skips_hooks_by_default_and_zero_outputs(
    chain: FakeChain, tokens: tuple[Token, Token, Token], caplog: pytest.LogCaptureFixture
) -> None:
    weth, usdc, _ = tokens
    plain = make_pool(POOL_ID, (weth, usdc))
    hooked = make_pool(HOOKED_POOL_ID, (weth, usdc), hooks=HOOK)
    empty = make_pool("0x" + "ef" * 32, (weth, usdc))
    calls_seen: list[bytes] = []

    def respond(call_data: bytes) -> bytes:
        calls_seen.append(call_data)
        return encode(
            ["uint256", "uint256"], [2_000 * 10**6 if len(calls_seen) == 1 else 0, 90_000]
        )

    chain.contracts[QUOTER] = respond

    with caplog.at_level(logging.INFO, logger="pool_prices.dex.v4"):
        async with open_web3(chain.url) as w3:
            quotes = await v4.quote_many(w3, make_dex(), [plain, hooked, empty], weth, usdc, 10**18)

    assert [q.pool.address for q in quotes] == [POOL_ID]
    assert quotes[0].amount_out == quotes[0].pool_liquidity_out == 2_000 * 10**6
    assert chain.chunk_sizes == [2]
    assert any("has hooks" in m for m in caplog.messages)


async def test_allow_hooks_includes_hooked_pools(
    chain: FakeChain, tokens: tuple[Token, Token, Token]
) -> None:
    weth, usdc, _ = tokens
    chain.contracts[QUOTER] = encode(["uint256", "uint256"], [123, 1])
    pool = make_pool(HOOKED_POOL_ID, (weth, usdc), hooks=HOOK)
    async with open_web3(chain.url) as w3:
        quotes = await v4.quote_many(w3, make_dex(), [pool], weth, usdc, 10**18, allow_hooks=True)
    assert [q.amount_out for q in quotes] == [123]


async def test_quote_many_ignores_v2_v3_pools_and_validates_input(
    chain: FakeChain, tokens: tuple[Token, Token, Token]
) -> None:
    weth, usdc, _ = tokens
    v3_pool = Pool(address=addr(1), dex_id=4, tokens=(weth, usdc), fee=500)
    async with open_web3(chain.url) as w3:
        assert await v4.quote_many(w3, make_dex(), [v3_pool], weth, usdc, 10**18) == []
        with pytest.raises(UnsupportedPairError):
            await v4.quote_many(w3, make_dex(), [], weth, usdc, 2**128)
        with pytest.raises(MisconfiguredDexError):
            await v4.quote_many(w3, make_dex(quoter=None), [], weth, usdc, 10**18)
    assert chain.chunk_sizes == []
