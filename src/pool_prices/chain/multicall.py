import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from eth_abi.abi import decode, encode
from web3 import AsyncWeb3

from pool_prices.chain.stats import record_rpc_call
from pool_prices.retry import retry

MULTICALL3_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11"

DEFAULT_CHUNK_SIZE = 200
DEFAULT_MAX_CONCURRENT = 4


@dataclass(frozen=True, slots=True)
class Call:
    target: str
    call_data: bytes
    allow_failure: bool = True


@dataclass(frozen=True, slots=True)
class CallResult:
    success: bool
    return_data: bytes


def selector(signature: str) -> bytes:
    return bytes(AsyncWeb3.keccak(text=signature)[:4])


AGGREGATE3 = selector("aggregate3((address,bool,bytes)[])")


async def aggregate3(
    w3: AsyncWeb3[Any],
    calls: Sequence[Call],
    *,
    multicall_address: str = MULTICALL3_ADDRESS,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    retry_attempts: int = 3,
    block_identifier: int | None = None,
) -> list[CallResult]:
    if chunk_size <= 0 or max_concurrent <= 0:
        raise ValueError("chunk_size and max_concurrent must be positive")
    if not calls:
        return []

    target = AsyncWeb3.to_checksum_address(multicall_address)
    semaphore = asyncio.Semaphore(max_concurrent)

    async def run_chunk(chunk: Sequence[Call]) -> list[CallResult]:
        payload = [(call.target, call.allow_failure, call.call_data) for call in chunk]
        data = AGGREGATE3 + encode(["(address,bool,bytes)[]"], [payload])

        async def attempt() -> list[tuple[bool, bytes]]:
            record_rpc_call()
            response = await w3.eth.call(
                {"to": target, "data": data}, block_identifier=block_identifier
            )
            return list(decode(["(bool,bytes)[]"], response)[0])

        async with semaphore:
            raw = await retry(attempt, attempts=retry_attempts)
        return [CallResult(success, returned) for success, returned in raw]

    chunks = [calls[start : start + chunk_size] for start in range(0, len(calls), chunk_size)]
    tasks = [asyncio.create_task(run_chunk(chunk)) for chunk in chunks]
    try:
        per_chunk = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise

    return [result for chunk_results in per_chunk for result in chunk_results]
