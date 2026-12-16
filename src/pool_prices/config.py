from functools import lru_cache
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveInt,
    UrlConstraints,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from pool_prices.models import ADDRESS_PATTERN

MULTICALL_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11"
HttpsUrl = Annotated[HttpUrl, UrlConstraints(allowed_schemes=["https"])]
MANUAL_SOURCE = "manual"  # tokens listed by hand (seeds)


class ChainConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    chain_id: PositiveInt
    rpc_url: str = Field(min_length=6)
    multicall_address: Annotated[str, Field(pattern=ADDRESS_PATTERN)] = MULTICALL_ADDRESS
    request_timeout_seconds: float | None = Field(default=None, gt=0)


class TokenListSource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str = Field(pattern="^[a-z0-9][a-z0-9_-]{0,31}$")
    url: HttpsUrl


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
    )

    database_url: str = Field(description="Postgres URL")
    chains: list[ChainConfig] = Field(min_length=1, description="JSON array of chains")
    request_timeout_seconds: float = Field(default=10.0, gt=0)
    log_level: str = "INFO"
    log_json: bool = False
    cache_ttl_seconds: int = 3
    intermediates_ttl: float = Field(default=60.0, ge=0)
    token_lists: list[TokenListSource] = Field(
        default_factory=list, description="JSON array of token lists to sync"
    )

    @model_validator(mode="after")
    def token_list_sources_are_unique(self) -> Self:
        sources = [item.source for item in self.token_lists]
        if MANUAL_SOURCE in sources:
            raise ValueError(f"token list source {MANUAL_SOURCE!r} is reserved")
        if len(set(sources)) != len(sources):
            raise ValueError("duplicate source in TOKEN_LISTS")
        return self

    @model_validator(mode="after")
    def chains_ids_are_unique(self) -> Self:
        seen: set[int] = set()
        for chain in self.chains:
            if chain.chain_id in seen:
                raise ValueError(f"duplicate chain_id {chain.chain_id} in CHAINS")
            seen.add(chain.chain_id)

        return self

    @property
    def chain_ids(self) -> tuple[int, ...]:
        return tuple(chain.chain_id for chain in self.chains)

    def chain(self, chain_id: int) -> ChainConfig:
        for chain in self.chains:
            if chain.chain_id == chain_id:
                return chain
        raise KeyError(chain_id)

    def timeout_for(self, chain_id: int) -> float:
        override = self.chain(chain_id).request_timeout_seconds
        return override if override is not None else self.request_timeout_seconds


@lru_cache
def get_settings() -> Settings:
    return Settings()
