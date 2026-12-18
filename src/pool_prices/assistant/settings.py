import os
from decimal import Decimal

from dotenv import dotenv_values
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from pool_prices.assistant.pricing import LongPromptPrices, ModelPrices
from pool_prices.config import Settings

# https://platform.claude.com/docs/en/about-claude/pricing, checked on 2026-12-16.
# cache_write is the price of the five-minute cache, the only one the assistant uses.
DEFAULT_PRICES = {
    "claude-sonnet-5-5": ModelPrices(
        input=Decimal("2"),
        output=Decimal("10"),
        cache_write=Decimal("2.5"),
        cache_read=Decimal("0.1"),
    ),
    "claude-haiku-5-5": ModelPrices(
        input=Decimal("0.1"),
        output=Decimal("0.5"),
        cache_write=Decimal("0.125"),
        cache_read=Decimal("0.01"),
        long_prompt=LongPromptPrices(
            over_tokens=100_000,
            input=Decimal("0.5"),
            output=Decimal("2.5"),
            cache_write=Decimal("0.625"),
            cache_read=Decimal("0.05"),
        ),
    ),
}


class AssistantSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ASSISTANT_", env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    model: str = "claude-sonnet-5-5"
    prices: dict[str, ModelPrices] = Field(default=DEFAULT_PRICES)
    prompt_cache: bool = True
    max_tokens: int = Field(default=16_000, ge=1, le=128_000)
    max_steps: int = Field(default=10, ge=1)
    max_tool_result_chars: int = Field(default=20_000, ge=1_000)
    max_question_seconds: float = Field(default=120.0, gt=0)
    max_question_usd: Decimal = Field(default=Decimal("0.5"), gt=0)
    api_max_retries: int = Field(default=3, ge=0)
    api_timeout_seconds: float = Field(default=60.0, gt=0)
    tool_timeout_seconds: float = Field(default=30.0, gt=0)
    compact_keep_questions: int = Field(default=3, ge=0)
    compact_min_chars: int = Field(default=20_000, ge=1)
    anthropic_api_key: SecretStr = Field(validation_alias="ANTHROPIC_API_KEY")

    @field_validator("prices")
    @classmethod
    def _add_default_prices(cls, prices: dict[str, ModelPrices]) -> dict[str, ModelPrices]:
        return {**DEFAULT_PRICES, **prices}


def server_environment() -> dict[str, str]:
    """Settings of the MCP server, from the environment and the dotenv file.

    Only the fields of Settings are passed on, so the server never sees ANTHROPIC_API_KEY.
    """
    env_file = Settings.model_config.get("env_file")
    found = dotenv_values(env_file) if isinstance(env_file, str) else {}
    merged = {
        name.upper(): value
        for name, value in (*found.items(), *os.environ.items())
        if value is not None
    }
    names = (field.upper() for field in Settings.model_fields)
    return {name: merged[name] for name in names if name in merged}
