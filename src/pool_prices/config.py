from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

MULTICALL_ADDRESS = "0xcA11bde05977b3631167028862bE2a173976CA11"

MAINNET_INTERMEDIATES = (
    "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2",
    "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
    "0x6B175474E89094C44Da98b954EedeAC495271d0F",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
    )

    database_url: str = Field(description="Postgres URL")
    rpc_url: str = Field(description="Ethereum HTTP RPC")
    multicall_address: str = MULTICALL_ADDRESS
    request_timeout_seconds: float = Field(default=10.0, gt=0)
    log_level: str = "INFO"
    log_json: bool = False
    cache_ttl_seconds: int = 3
    intermediate_tokens: list[str] = Field(default_factory=lambda: list(MAINNET_INTERMEDIATES))


@lru_cache
def get_settings() -> Settings:
    return Settings()
