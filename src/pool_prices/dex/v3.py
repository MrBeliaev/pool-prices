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
from pool_prices.errors import MisconfiguredDexError
from pool_prices.models import Dex, Pool, Quote, Token

logger = logging.getLogger(__name__)

QUOTE_EXACT_INPUT_SINGLE = selector(
    "quoteExactInputSingle((address,address,uint256,uint24,uint160))"
)
BALANCE_OF = selector("balanceOf(address)")
_QUOTE_RESPONSE_TYPES = ["uint256", "uint160", "uint32", "uint256"]
_QUOTE_RESPONSE_SIZE = 4 * 32


def build_quote_call(
    quoter_address: str, token_in: str, token_out: str, amount_in: int, fee: int
) -> Call:
    params = (token_in, token_out, amount_in, fee, 0)
    call_data = QUOTE_EXACT_INPUT_SINGLE + encode(
        ["(address,address,uint256,uint24,uint160)"], [params]
    )

    return Call(target=quoter_address, call_data=call_data)


def build_balance_call(token_address: str, holder: str) -> Call:
    return Call(target=token_address, call_data=BALANCE_OF + encode(["address"], [holder]))


def decode_amount_out(result: CallResult) -> int | None:
    if not result.success or len(result.return_data) < _QUOTE_RESPONSE_SIZE:
        return None
    amount_out = decode(_QUOTE_RESPONSE_TYPES, result.return_data)[0]
    return int(amount_out)


def decode_balance(result: CallResult) -> int | None:
    if not result.success or len(result.return_data) < 32:
        return None
    return int(decode(["uint256"], result.return_data)[0])


async def quote_many(
    w3: AsyncWeb3[Any],
    dex: Dex,
    pools: Sequence[Pool],
    token_in: Token,
    token_out: Token,
    amount_in: int,
    block: int | None = None,
    *,
    multicall_address: str = MULTICALL3_ADDRESS,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT,
) -> list[Quote]:
    if dex.quoter_address is None:
        raise MisconfiguredDexError(f"Dex {dex.id}: {dex.name} has no quoter address configured")
    candidates = [
        pool
        for pool in pools
        if not pool.is_v4 and len(pool.tokens) == 2 and pool.supports_pair(token_in, token_out)
    ]
    calls: list[Call] = []
    for pool in candidates:
        calls.append(
            build_quote_call(
                dex.quoter_address, token_in.address, token_out.address, amount_in, pool.fee
            )
        )
        calls.append(build_balance_call(token_out.address, pool.address))
    results = await aggregate3(
        w3,
        calls,
        multicall_address=multicall_address,
        chunk_size=chunk_size,
        max_concurrent=max_concurrent,
        block_identifier=block,
    )

    quotes: list[Quote] = []
    for index, pool in enumerate(candidates):
        amount_out = decode_amount_out(results[2 * index])
        balance = decode_balance(results[2 * index + 1])
        if not amount_out:
            logger.info("pool %s: quoter returned nothing, skipped", pool.address)
        elif balance is None:
            logger.warning("pool %s: could not read balance, skipped", pool.address)
        else:
            quotes.append(
                Quote(
                    pool=pool,
                    token_in=token_in,
                    token_out=token_out,
                    amount_in=amount_in,
                    amount_out=amount_out,
                    pool_liquidity_out=balance,
                )
            )

    return quotes
