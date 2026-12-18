from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Self

from anthropic.types import Usage as ApiUsage
from pydantic import BaseModel, ConfigDict, Field

MILLION = 1_000_000


class UnknownModelError(Exception):
    """There are no prices for the model."""


class TokenPrices(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)
    cache_write: Decimal = Field(ge=0)
    cache_read: Decimal = Field(ge=0)


class LongPromptPrices(TokenPrices):
    """Prices of a request whose whole prompt, cached part included, is over a threshold."""

    over_tokens: int = Field(gt=0)


class ModelPrices(TokenPrices):
    long_prompt: LongPromptPrices | None = None


@dataclass(frozen=True, slots=True)
class Usage:
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0

    @classmethod
    def from_api(cls, usage: ApiUsage) -> Self:
        return cls(
            input=usage.input_tokens,
            output=usage.output_tokens,
            cache_write=usage.cache_creation_input_tokens or 0,
            cache_read=usage.cache_read_input_tokens or 0,
        )

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            input=self.input + other.input,
            output=self.output + other.output,
            cache_write=self.cache_write + other.cache_write,
            cache_read=self.cache_read + other.cache_read,
        )


@dataclass(frozen=True, slots=True)
class Spending:
    """Tokens together with their cost: the price of a token can differ between requests."""

    usage: Usage = Usage()
    cost: Decimal = Decimal(0)

    def __add__(self, other: "Spending") -> "Spending":
        return Spending(self.usage + other.usage, self.cost + other.cost)


def prices_of(model: str, table: Mapping[str, ModelPrices]) -> ModelPrices:
    try:
        return table[model]
    except KeyError:
        raise UnknownModelError(
            f"no prices for the model {model!r}, add them to ASSISTANT_PRICES"
        ) from None


def request_cost(usage: Usage, prices: ModelPrices) -> Decimal:
    """The cost of one request. Do not pass a sum: long prompts are priced per request."""
    prompt = usage.input + usage.cache_write + usage.cache_read
    rates: TokenPrices = prices
    if prices.long_prompt is not None and prompt > prices.long_prompt.over_tokens:
        rates = prices.long_prompt
    total = (
        usage.input * rates.input
        + usage.output * rates.output
        + usage.cache_write * rates.cache_write
        + usage.cache_read * rates.cache_read
    )
    return total / MILLION
