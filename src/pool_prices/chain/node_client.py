from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from aiohttp import ClientTimeout
from web3 import AsyncHTTPProvider, AsyncWeb3


def make_web3(rpc_url: str, timeout_seconds: float = 10.0) -> AsyncWeb3[AsyncHTTPProvider]:
    provider = AsyncHTTPProvider(
        rpc_url,
        request_kwargs={"timeout": ClientTimeout(total=timeout_seconds)},
        exception_retry_configuration=None,
    )
    w3 = AsyncWeb3(provider)
    # It asks for eth_chainId twice before every eth_call; open_chains checks the chain once.
    w3.middleware_onion.remove("validation")
    return w3


@asynccontextmanager
async def open_web3(
    rpc_url: str, timeout_seconds: float = 10.0
) -> AsyncGenerator[AsyncWeb3[AsyncHTTPProvider]]:
    w3 = make_web3(rpc_url, timeout_seconds)
    try:
        yield w3
    finally:
        await w3.provider.disconnect()
