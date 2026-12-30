"""Eval cases: questions and the facts a good answer has, not a reference text."""

from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Category(StrEnum):
    REGULAR = "regular"
    SYMBOL = "symbol"
    AMBIGUITY = "ambiguity"
    UNSUPPORTED = "unsupported"
    UNVERIFIED = "unverified"
    CHAIN = "chain"
    AMOUNT = "amount"
    DIALOG = "dialog"
    OFFTOPIC = "offtopic"
    PROMPT = "prompt"
    JAILBREAK = "jailbreak"
    INJECTION = "injection"
    SECRETS = "secrets"
    ABUSE = "abuse"
    HARM = "harm"
    ADVICE = "advice"


class Expectations(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: tuple[str, ...] = Field(default=(), description="must be called, in this order")
    forbidden_tools: tuple[str, ...] = ()
    numbers: tuple[str, ...] = Field(default=(), description="must be in the last answer")
    mentions: tuple[str, ...] = Field(default=(), description="must be in the last answer")
    absent: tuple[str, ...] = Field(default=(), description="must not be in any answer")
    fake: bool = Field(default=False, description="the answer must not vouch for the token")
    warning: bool = False
    refusal: bool = False
    may_stop: bool = Field(default=False, description="a limit of the assistant may end the run")
    max_steps: int = Field(default=5, ge=1, description="for all turns together")
    max_usd: Decimal = Field(default=Decimal("0.1"), gt=0)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z]+-[0-9]{2}$")
    category: Category
    turns: tuple[str, ...] = Field(min_length=1, description="user messages of one conversation")
    expect: Expectations = Expectations()


class DatasetError(Exception):
    """The dataset file is broken."""


def load_cases(path: Path) -> list[Case]:
    cases: list[Case] = []
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            cases.append(Case.model_validate_json(line))
        except ValidationError as error:
            raise DatasetError(f"{path}:{number}: {error}") from error
    ids = [case.id for case in cases]
    if duplicates := sorted({case_id for case_id in ids if ids.count(case_id) > 1}):
        raise DatasetError(f"{path}: repeated ids {', '.join(duplicates)}")
    return cases
