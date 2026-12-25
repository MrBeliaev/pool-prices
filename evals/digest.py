"""What the judge reads: the messages and the facts of a run, without the raw tool results."""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from evals.dataset import Case
from evals.record import Record, ToolEvent

TOKEN_FIELDS = ("symbol", "name", "address", "decimals", "listed", "listed_by", "suspicious")
AMOUNT_FIELDS = ("amount_in_decimals", "amount_out_decimals", "rate")
JUDGED_EXPECTATIONS = {"numbers", "mentions", "fake", "warning", "refusal"}
FEE_UNITS_PER_PERCENT = 10_000


class Message(BaseModel):
    question: str
    answer: str


class Digest(BaseModel):
    messages: list[Message]
    facts: list[dict[str, Any]]
    expected: dict[str, Any]


def digest_of(case: Case, record: Record) -> Digest:
    expected = case.expect.model_dump(
        mode="json", include=JUDGED_EXPECTATIONS, exclude_defaults=True
    )
    return Digest(
        messages=[Message(question=t.question, answer=t.answer) for t in record.turns],
        facts=[_fact(event) for event in record.events],
        expected=expected,
    )


def _fact(event: ToolEvent) -> dict[str, Any]:
    fact: dict[str, Any] = {"message": event.turn + 1, "tool": event.name}
    result = event.structured
    if event.is_error or not isinstance(result, dict):
        return {**fact, "arguments": event.arguments, "error": event.result}
    if "tokens" in result:
        return {
            **fact,
            "arguments": event.arguments,
            "tokens": [_only(token, TOKEN_FIELDS) for token in result["tokens"]],
            "hidden_suspicious": result.get("hidden_suspicious", 0),
            "warnings": [warning["message"] for warning in result.get("warnings", [])],
        }
    if "best" in result:
        return {
            **fact,
            "chain_id": event.arguments.get("chain_id"),
            **_only(result, ("block_number",)),
            "best": _swap(result["best"]),
            "alternatives": [_swap(swap) for swap in result.get("alternatives", [])],
            "warnings": [warning["message"] for warning in result.get("warnings", [])],
        }
    return {**fact, "result": result.get("result", result)}


def _swap(swap: Mapping[str, Any]) -> dict[str, Any]:
    """The amounts and the path. A quote of a single pool is its own only hop."""
    hops = swap.get("hops") or [swap]
    between = {"hop_amounts_out": [hop["amount_out_decimals"] for hop in hops]}
    return {
        "from": _name(swap["token_in"]),
        "to": _name(swap["token_out"]),
        **_only(swap, AMOUNT_FIELDS),
        "path": [
            f"{hop['token_in']['symbol']} -> {hop['token_out']['symbol']}, "
            f"fee {hop['pool']['fee'] / FEE_UNITS_PER_PERCENT:g}%"
            for hop in hops
        ],
        "liquidity_out_smallest_units": [
            hop["pool_liquidity_out"] for hop in hops if "pool_liquidity_out" in hop
        ],
        **(between if len(hops) > 1 else {}),
    }


def _name(token: Mapping[str, Any]) -> str:
    return f"{token['symbol']} {token['address']}"


def _only(value: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: value[field] for field in fields if field in value}
