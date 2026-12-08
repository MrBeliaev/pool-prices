import asyncio
import logging
from collections.abc import AsyncGenerator, Iterable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from web3 import AsyncWeb3

from pool_prices.chain.node_client import open_web3
from pool_prices.config import ChainConfig
from pool_prices.errors import ChainMismatchError, UnsupportedChainError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ChainContext:
    chain_id: int
    w3: AsyncWeb3[Any]
    multicall_address: str
    timeout: float


class ChainRegistry:
    def __init__(self, contexts: Iterable[ChainContext]) -> None:
        self._by_id: dict[int, ChainContext] = {}
        for ctx in contexts:
            if ctx.chain_id in self._by_id:
                raise ValueError(f"duplicate chain_id {ctx.chain_id}")
            self._by_id[ctx.chain_id] = ctx
        if not self._by_id:
            raise ValueError("at least one chain is required")

    def get(self, chain_id: int) -> ChainContext:
        try:
            return self._by_id[chain_id]
        except KeyError:
            supported = ", ".join(map(str, self._by_id))
            raise UnsupportedChainError(
                f"chain {chain_id} is not supported (supported: {supported})"
            ) from None

    def ids(self) -> tuple[int, ...]:
        return tuple(self._by_id)

    def __contains__(self, chain_id: object) -> bool:
        return chain_id in self._by_id

    def __iter__(self) -> Iterator[ChainContext]:
        return iter(self._by_id.values())

    def __len__(self) -> int:
        return len(self._by_id)


async def verify_chain_id(ctx: ChainContext) -> bool:
    try:
        async with asyncio.timeout(ctx.timeout):
            actual = int(await ctx.w3.eth.chain_id)
    except Exception as error:
        status = getattr(error, "status", None)
        logger.warning(
            "chain %s: rpc unreachable at startup, chain_id not verified (%s%s)",
            ctx.chain_id,
            type(error).__name__,
            f", status {status}" if status else "",
        )
        return False
    if actual != ctx.chain_id:
        raise ChainMismatchError(f"CHAINS entry {ctx.chain_id} points to an RPC of chain {actual}")
    return True


@asynccontextmanager
async def open_chains(
    configs: Sequence[ChainConfig],
    *,
    default_timeout: float,
    verify: bool = True,
) -> AsyncGenerator[ChainRegistry]:
    async with AsyncExitStack() as stack:
        contexts: list[ChainContext] = []
        for config in configs:
            timeout = config.request_timeout_seconds or default_timeout
            w3 = await stack.enter_async_context(open_web3(config.rpc_url, timeout))
            contexts.append(
                ChainContext(
                    chain_id=config.chain_id,
                    w3=w3,
                    multicall_address=config.multicall_address,
                    timeout=timeout,
                )
            )
        registry = ChainRegistry(contexts)
        if verify:
            verified = await asyncio.gather(*(verify_chain_id(ctx) for ctx in registry))
            logger.info(
                "chains configured: %s (verified: %s)",
                list(registry.ids()),
                [ctx.chain_id for ctx, ok in zip(registry, verified, strict=True) if ok],
            )
        yield registry
