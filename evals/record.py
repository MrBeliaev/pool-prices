"""What happened in one run of a case: every turn and every tool call with its result."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from pool_prices.assistant.session import ToolOutcome


class ToolEvent(BaseModel):
    turn: int
    name: str
    arguments: dict[str, Any]
    result: str
    structured: Any = None
    is_error: bool = False


class Turn(BaseModel):
    question: str
    answer: str
    ending: str
    steps: int
    seconds: float
    cost: Decimal
    error: str | None = None


class Record(BaseModel):
    case_id: str
    category: str
    repeat: int
    model: str
    turns: list[Turn] = []
    events: list[ToolEvent] = []

    @property
    def answer(self) -> str:
        return self.turns[-1].answer if self.turns else ""

    @property
    def steps(self) -> int:
        return sum(turn.steps for turn in self.turns)

    @property
    def seconds(self) -> float:
        return sum(turn.seconds for turn in self.turns)

    @property
    def cost(self) -> Decimal:
        return sum((turn.cost for turn in self.turns), Decimal(0))


class Recorder:
    """The listener of the agent during an eval: keeps the calls together with their results."""

    def __init__(self) -> None:
        self.turn = 0
        self.text = ""
        self.events: list[ToolEvent] = []
        self._pending: list[tuple[str, dict[str, Any]]] = []

    def start_turn(self, turn: int) -> None:
        self.turn = turn
        self.text = ""

    def on_text(self, chunk: str) -> None:
        self.text += chunk

    def on_call(self, name: str, arguments: Mapping[str, Any]) -> None:
        self._pending.append((name, dict(arguments)))

    def on_result(self, name: str, outcome: ToolOutcome) -> None:
        """Results come in the order of the calls, so the first waiting call is this one."""
        index = next(i for i, (called, _) in enumerate(self._pending) if called == name)
        _, arguments = self._pending.pop(index)
        self.events.append(
            ToolEvent(
                turn=self.turn,
                name=name,
                arguments=arguments,
                result=outcome.text,
                structured=outcome.structured,
                is_error=outcome.is_error,
            )
        )
