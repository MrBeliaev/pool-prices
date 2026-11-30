import logging
from collections.abc import Sequence
from typing import Any

from eth_abi.abi import decode, encode
from web3 import AsyncWeb3

from pool_prices.chain.multicall import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_MAX_CONCURRENT,
    MULTICALL3_ADDRESS,
    Call,
    CallResult,
    aggregate3,
    selector,
)
from pool_prices.errors import MisconfiguredDexError, UnsupportedPairError
from pool_prices.models import ZERO_ADDRESS, Dex, Pool, Quote, Token

logger = logging.getLogger(__name__)

QUOTE_EXACT_INPUT_SINGLE = selector(
    "quoteExactInputSingle(((address,address,uint24,int24,address),bool,uint128,bytes))"
)
_PARAMS_TYPE = "((address,address,uint24,int24,address),bool,uint128,bytes)"
_UINT128_MAX = 2**128 - 1


def build_quote_call(
    quoter_address: str, pool: Pool, token_in: Token, token_out: Token, amount_in: int
) -> Call:
    assert pool.tick_spacing is not None and pool.hooks is not None
    currency0, currency1 = sorted((token_in.address, token_out.address))
    pool_key = (currency0, currency1, pool.fee, pool.tick_spacing, pool.hooks)
    zero_for_one = token_in.address == currency0
    params = (pool_key, zero_for_one, amount_in, b"")
    return Call(
        target=quoter_address, call_data=QUOTE_EXACT_INPUT_SINGLE + encode([_PARAMS_TYPE], [params])
    )


def decode_amount_out(result: CallResult) -> int | None:
    if not result.success or len(result.return_data) < 64:
        return None
    return int(decode(["uint256", "uint256"], result.return_data)[0])


async def quote_many(
    w3: AsyncWeb3[Any],
    dex: Dex,
    pools: Sequence[Pool],
    token_in: Token,
    token_out: Token,
    amount_in: int,
    block: int | None = None,
    *,
    allow_hooks: bool = False,
    multicall_address: str = MULTICALL3_ADDRESS,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT,
) -> list[Quote]:
    if dex.quoter_address is None:
        raise MisconfiguredDexError(f"dex {dex.id} ({dex.name}) has no quoter_address")
    if amount_in > _UINT128_MAX:
        raise UnsupportedPairError("amount_in does not fit uint128 (v4 limit)")

    candidates: list[Pool] = []
    for pool in pools:
        if not pool.is_v4 or len(pool.tokens) != 2 or not pool.supports_pair(token_in, token_out):
            continue
        if pool.hooks != ZERO_ADDRESS and not allow_hooks:
            logger.info("pool %s: has hooks %s, skipped", pool.address, pool.hooks)
            continue
        candidates.append(pool)

    calls = [
        build_quote_call(dex.quoter_address, pool, token_in, token_out, amount_in)
        for pool in candidates
    ]
    results = await aggregate3(
        w3,
        calls,
        multicall_address=multicall_address,
        chunk_size=chunk_size,
        max_concurrent=max_concurrent,
        block_identifier=block,
    )

    quotes: list[Quote] = []
    for pool, result in zip(candidates, results, strict=True):
        amount_out = decode_amount_out(result)
        if not amount_out:
            logger.info("pool %s: quoter returned nothing, skipped", pool.address)
            continue
        quotes.append(
            Quote(
                pool=pool,
                token_in=token_in,
                token_out=token_out,
                amount_in=amount_in,
                amount_out=amount_out,
                pool_liquidity_out=amount_out,
            )
        )
    return quotes
