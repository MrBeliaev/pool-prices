import logging
import socket
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from pool_prices.chain import registry as registry_module
from pool_prices.chain.node_client import open_web3
from pool_prices.chain.registry import (
    ChainContext,
    ChainRegistry,
    open_chains,
    verify_chain_id,
)
from pool_prices.config import MULTICALL_ADDRESS, ChainConfig
from pool_prices.errors import ChainMismatchError, UnsupportedChainError
from tests.conftest import ChainFactory

ZKSYNC_MULTICALL = "0xF9cda624FBC7e059355ce98a31693d299FACd963"


@pytest.fixture
def closed_port_url() -> str:
    """URL of a local port nobody listens on: connections are refused immediately."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/"


class Opened:
    def __init__(self) -> None:
        self.opened: list[str] = []
        self.closed: list[str] = []


@pytest.fixture
def track_providers(monkeypatch: pytest.MonkeyPatch) -> Opened:
    """Wraps the real open_web3 used by the registry to record open/close per RPC url."""
    seen = Opened()

    @asynccontextmanager
    async def tracking(rpc_url: str, *args: Any, **kwargs: Any) -> AsyncGenerator[Any]:
        async with open_web3(rpc_url, *args, **kwargs) as w3:
            seen.opened.append(rpc_url)
            try:
                yield w3
            finally:
                seen.closed.append(rpc_url)

    monkeypatch.setattr(registry_module, "open_web3", tracking)
    return seen


def context(chain_id: int, w3: Any = None, timeout: float = 5.0) -> ChainContext:
    return ChainContext(
        chain_id=chain_id, w3=w3, multicall_address=MULTICALL_ADDRESS, timeout=timeout
    )


def config(chain_id: int, rpc_url: str, **kwargs: Any) -> ChainConfig:
    return ChainConfig(chain_id=chain_id, rpc_url=rpc_url, **kwargs)


# --- ChainContext ---


def test_chain_context_is_immutable() -> None:
    ctx = context(1)

    with pytest.raises(AttributeError):
        ctx.chain_id = 2  # type: ignore[misc]


# --- ChainRegistry ---


def test_get_returns_context_of_known_chain() -> None:
    mainnet, base = context(1), context(8453)
    registry = ChainRegistry([mainnet, base])

    assert registry.get(1) is mainnet
    assert registry.get(8453) is base


def test_get_unknown_chain_raises_with_supported_list() -> None:
    registry = ChainRegistry([context(1), context(8453)])

    with pytest.raises(UnsupportedChainError, match=r"chain 56 .*supported: 1, 8453"):
        registry.get(56)


def test_unsupported_chain_error_does_not_chain_key_error() -> None:
    registry = ChainRegistry([context(1)])

    with pytest.raises(UnsupportedChainError) as info:
        registry.get(56)

    assert info.value.__cause__ is None
    assert info.value.__suppress_context__


def test_ids_and_iteration_keep_input_order() -> None:
    contexts = [context(8453), context(1), context(42161)]
    registry = ChainRegistry(contexts)

    assert registry.ids() == (8453, 1, 42161)
    assert list(registry) == contexts


def test_contains_and_len() -> None:
    registry = ChainRegistry([context(1), context(8453)])

    assert 1 in registry
    assert 8453 in registry
    assert 56 not in registry
    assert "1" not in registry
    assert len(registry) == 2


def test_registry_accepts_any_iterable() -> None:
    registry = ChainRegistry(context(i) for i in (1, 10))

    assert registry.ids() == (1, 10)


def test_duplicate_chain_id_is_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate chain_id 1"):
        ChainRegistry([context(1), context(1)])


def test_empty_registry_is_rejected() -> None:
    with pytest.raises(ValueError, match="at least one chain"):
        ChainRegistry([])


# --- verify_chain_id ---


async def test_verify_returns_true_when_chain_id_matches(make_chain: ChainFactory) -> None:
    fake = await make_chain(8453)

    async with open_web3(fake.url) as w3:
        assert await verify_chain_id(context(8453, w3)) is True

    assert fake.methods == ["eth_chainId"]


async def test_verify_raises_on_chain_id_mismatch(make_chain: ChainFactory) -> None:
    fake = await make_chain(1)

    async with open_web3(fake.url) as w3:
        with pytest.raises(ChainMismatchError, match=r"CHAINS entry 8453 .*chain 1\b"):
            await verify_chain_id(context(8453, w3))


async def test_verify_returns_false_and_warns_when_rpc_is_unreachable(
    closed_port_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async with open_web3(closed_port_url, timeout_seconds=2) as w3:
        with caplog.at_level(logging.WARNING, logger="pool_prices.chain.registry"):
            assert await verify_chain_id(context(1, w3)) is False

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "chain 1" in warnings[0].getMessage()
    assert "unreachable" in warnings[0].getMessage()


async def test_verify_warning_does_not_leak_rpc_url(
    make_chain: ChainFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Paid RPC urls carry the API key; an HTTP error repr includes the full url."""
    fake = await make_chain(1)
    fake.http_failures = [401]
    secret_url = fake.url + "?apikey=s3cr3t-api-key"

    async with open_web3(secret_url) as w3:
        with caplog.at_level(logging.WARNING, logger="pool_prices.chain.registry"):
            assert await verify_chain_id(context(1, w3)) is False

    ours = [r.getMessage() for r in caplog.records if r.name == "pool_prices.chain.registry"]
    assert ours, "expected a warning"
    assert not any("s3cr3t-api-key" in m for m in ours)


async def test_verify_gives_up_after_chain_timeout(make_chain: ChainFactory) -> None:
    fake = await make_chain(1)
    fake.chain_id_delay = 2.0

    started = time.perf_counter()
    async with open_web3(fake.url, timeout_seconds=10) as w3:
        assert await verify_chain_id(context(1, w3, timeout=0.2)) is False

    assert time.perf_counter() - started < 1.5


# --- open_chains ---


async def test_open_chains_builds_registry_from_configs(make_chain: ChainFactory) -> None:
    mainnet, zksync = await make_chain(1), await make_chain(324)
    configs = [
        config(1, mainnet.url),
        config(324, zksync.url, multicall_address=ZKSYNC_MULTICALL, request_timeout_seconds=3),
    ]

    async with open_chains(configs, default_timeout=7.0) as registry:
        assert registry.ids() == (1, 324)
        assert registry.get(1).multicall_address == MULTICALL_ADDRESS
        assert registry.get(1).timeout == 7.0
        assert registry.get(324).multicall_address == ZKSYNC_MULTICALL
        assert registry.get(324).timeout == 3.0
        assert int(await registry.get(324).w3.eth.chain_id) == 324

    assert mainnet.methods[0] == "eth_chainId"
    assert zksync.methods[0] == "eth_chainId"


async def test_open_chains_uses_a_separate_client_per_chain(make_chain: ChainFactory) -> None:
    mainnet, base = await make_chain(1), await make_chain(8453)

    async with open_chains(
        [config(1, mainnet.url), config(8453, base.url)], default_timeout=5.0, verify=False
    ) as registry:
        assert registry.get(1).w3 is not registry.get(8453).w3
        await registry.get(8453).w3.eth.block_number

    assert mainnet.methods == []
    assert base.methods == ["eth_blockNumber"]


async def test_open_chains_logs_configured_and_verified_chains_without_urls(
    make_chain: ChainFactory, closed_port_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    mainnet = await make_chain(1)
    configs = [config(1, mainnet.url), config(8453, closed_port_url, request_timeout_seconds=2)]

    with caplog.at_level(logging.INFO, logger="pool_prices.chain.registry"):
        async with open_chains(configs, default_timeout=5.0):
            pass

    ours = [r.getMessage() for r in caplog.records if r.name == "pool_prices.chain.registry"]
    assert any("[1, 8453]" in m and "verified: [1]" in m for m in ours)
    assert not any(mainnet.url in m or closed_port_url in m for m in ours)


async def test_mismatch_on_one_chain_aborts_startup_and_closes_every_provider(
    make_chain: ChainFactory, track_providers: Opened
) -> None:
    mainnet, wrong = await make_chain(1), await make_chain(1)
    configs = [config(1, mainnet.url), config(8453, wrong.url)]

    with pytest.raises(ChainMismatchError, match="8453"):
        async with open_chains(configs, default_timeout=5.0):
            pytest.fail("startup must not succeed with a mismatched chain")

    assert track_providers.opened == [mainnet.url, wrong.url]
    assert sorted(track_providers.closed) == sorted(track_providers.opened)


async def test_unreachable_chain_does_not_block_startup(
    make_chain: ChainFactory, closed_port_url: str
) -> None:
    mainnet = await make_chain(1)
    configs = [config(1, mainnet.url), config(8453, closed_port_url, request_timeout_seconds=2)]

    async with open_chains(configs, default_timeout=5.0) as registry:
        assert registry.ids() == (1, 8453)


async def test_verify_false_sends_no_requests(make_chain: ChainFactory) -> None:
    mainnet, wrong = await make_chain(1), await make_chain(1)
    configs = [config(1, mainnet.url), config(8453, wrong.url)]

    async with open_chains(configs, default_timeout=5.0, verify=False) as registry:
        assert registry.ids() == (1, 8453)

    assert mainnet.methods == []
    assert wrong.methods == []


async def test_chains_are_verified_concurrently(make_chain: ChainFactory) -> None:
    chains = [await make_chain(i) for i in (1, 10, 8453)]
    for fake in chains:
        fake.chain_id_delay = 0.4

    started = time.perf_counter()
    async with open_chains([config(f.chain_id, f.url) for f in chains], default_timeout=5.0):
        pass

    assert time.perf_counter() - started < 1.0


async def test_all_providers_are_closed_on_normal_exit(
    make_chain: ChainFactory, track_providers: Opened
) -> None:
    mainnet, base = await make_chain(1), await make_chain(8453)

    async with open_chains([config(1, mainnet.url), config(8453, base.url)], default_timeout=5.0):
        assert track_providers.closed == []

    assert track_providers.closed == [base.url, mainnet.url]


async def test_providers_are_closed_when_body_raises(
    make_chain: ChainFactory, track_providers: Opened
) -> None:
    mainnet = await make_chain(1)

    with pytest.raises(RuntimeError, match="boom"):
        async with open_chains([config(1, mainnet.url)], default_timeout=5.0):
            raise RuntimeError("boom")

    assert track_providers.closed == [mainnet.url]


async def test_duplicate_configs_are_rejected_and_providers_closed(
    make_chain: ChainFactory, track_providers: Opened
) -> None:
    mainnet = await make_chain(1)

    with pytest.raises(ValueError, match="duplicate chain_id"):
        async with open_chains(
            [config(1, mainnet.url), config(1, mainnet.url)], default_timeout=5.0
        ):
            pass

    assert len(track_providers.closed) == 2
    assert mainnet.methods == []
