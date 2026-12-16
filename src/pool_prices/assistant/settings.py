import os

from dotenv import dotenv_values
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from pool_prices.config import Settings


class AssistantSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ASSISTANT_", env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    model: str = "claude-sonnet-5-5"
    max_tokens: int = Field(default=16_000, ge=1, le=21_000)
    max_steps: int = Field(default=10, ge=1)
    max_tool_result_chars: int = Field(default=20_000, ge=1_000)
    tool_timeout_seconds: float = Field(default=60.0, gt=0)
    anthropic_api_key: SecretStr = Field(validation_alias="ANTHROPIC_API_KEY")


def server_environment() -> dict[str, str]:
    """Settings of the MCP server, from the environment and the dotenv file.

    Only the fields of Settings are passed on, so the server never sees ANTROPIC_API_KEY.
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
