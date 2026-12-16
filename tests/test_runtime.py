"""open_runtime: one place that builds the quote provider for the HTTP API and the MCP server."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from pool_prices import runtime as runtime_module
from pool_prices.caching_service import CachingPriceService
from pool_prices.chain.registry import ChainContext, ChainRegistry
from pool_prices.config import MULTICALL_ADDRESS, ChainConfig, Settings
from pool_prices.runtime import open_runtime
from pool_prices.service import PriceService


class Opened:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.db_dsn: str | None = None
        self.chain_args: tuple[Any, ...] = ()
        self.registry = ChainRegistry(
            [ChainContext(chain_id=1, w3=object(), multicall_address=MULTICALL_ADDRESS, timeout=7)]  # type: ignore[arg-type]
        )
        self.db = object()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Opened:
    seen = Opened()

    @asynccontextmanager
    async def fake_open_db(dsn: str, **_: Any) -> AsyncGenerator[object]:
        seen.db_dsn = dsn
        seen.events.append("db open")
        try:
            yield seen.db
        finally:
            seen.events.append("db close")

    @asynccontextmanager
    async def fake_open_chains(configs: Any, **kwargs: Any) -> AsyncGenerator[ChainRegistry]:
        seen.chain_args = (configs, kwargs)
        seen.events.append("chains open")
        try:
            yield seen.registry
        finally:
            seen.events.append("chains close")

    monkeypatch.setattr(runtime_module, "open_db", fake_open_db)
    monkeypatch.setattr(runtime_module, "open_chains", fake_open_chains)
    return seen


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql://u:p@localhost/db",
        "chains": [ChainConfig(chain_id=1, rpc_url="http://localhost:8545")],
        "request_timeout_seconds": 7.0,
        "cache_ttl_seconds": 9,
        "intermediates_ttl": 30.0,
        **overrides,
    }
    return Settings(_env_file=None, **values)


async def test_runtime_wires_db_chains_service_and_cache(opened: Opened) -> None:
    s = settings()

    async with open_runtime(s) as runtime:
        assert runtime.chains is opened.registry
        assert runtime.db is opened.db
        assert isinstance(runtime.provider, CachingPriceService)
        inner = runtime.provider._inner  # noqa: SLF001
        assert isinstance(inner, PriceService)
        assert inner._db is opened.db  # noqa: SLF001
        assert inner._chains is opened.registry  # noqa: SLF001

    assert opened.db_dsn == s.database_url
    configs, kwargs = opened.chain_args
    assert configs == s.chains
    assert kwargs == {"default_timeout": 7.0}


async def test_runtime_closes_chains_before_db(opened: Opened) -> None:
    async with open_runtime(settings()):
        assert opened.events == ["db open", "chains open"]

    assert opened.events == ["db open", "chains open", "chains close", "db close"]


async def test_runtime_closes_everything_when_the_body_raises(opened: Opened) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        async with open_runtime(settings()):
            raise RuntimeError("boom")

    assert opened.events[-2:] == ["chains close", "db close"]


async def test_cache_events_are_forwarded(opened: Opened) -> None:
    events: list[str] = []

    async with open_runtime(settings(), on_cache_event=events.append) as runtime:
        on_event = runtime.provider._on_event  # noqa: SLF001
        on_event("hit")

    assert events == ["hit"]


async def test_cache_ttl_comes_from_settings(opened: Opened) -> None:
    async with open_runtime(settings(cache_ttl_seconds=0)) as runtime:
        cache = runtime.provider._results  # noqa: SLF001
        assert cache._ttl == 0  # noqa: SLF001
