from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from pool_prices.caching_service import CachingPriceService
from pool_prices.chain.registry import ChainRegistry, open_chains
from pool_prices.config import Settings
from pool_prices.db import DB, open_db
from pool_prices.service import PriceService


@dataclass(frozen=True, slots=True)
class Runtime:
    provider: CachingPriceService
    chains: ChainRegistry
    db: DB


@asynccontextmanager
async def open_runtime(
    settings: Settings, *, on_cache_event: Callable[[str], None] | None = None
) -> AsyncGenerator[Runtime]:
    async with (
        open_db(settings.database_url) as db,
        open_chains(settings.chains, default_timeout=settings.request_timeout_seconds) as chains,
    ):
        service = PriceService(
            db,
            chains,
            intermediates_ttl=settings.intermediates_ttl,
        )
        provider = CachingPriceService(
            service,
            ttl=settings.cache_ttl_seconds,
            on_event=on_cache_event,
        )
        yield Runtime(provider=provider, chains=chains, db=db)
