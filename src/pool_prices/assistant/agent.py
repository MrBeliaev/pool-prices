import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from anthropic import AsyncAnthropic
from anthropic.types import ContentBlock, MessageParam, ToolUseBlock
from mcp.types import Tool

from pool_prices.assistant.session import ToolOutcome
from pool_prices.assistant.tools import to_api_result, to_api_tools

logger = logging.getLogger(__name__)

ROLE = """\
You are a console assistant that answers questions about token prices on decentralized
exchanges (DEX).

- Answer in the language of the user's question, briefly, in plain text without Markdown.
- Take every number from tool results of this conversation. Never use prices from memory; if
  the tools gave no number, say so.
- Put every warning from the results before the price.
- Prices change: call the tools again for every new price question.
"""

FAILED_CALL = ToolOutcome(text="The tool call failed. No result is available.", is_error=True)


class ToolSession(Protocol):
    @property
    def tools(self) -> Sequence[Tool]: ...

    @property
    def instructions(self) -> str: ...

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome: ...


class Ending(StrEnum):
    DONE = "done"
    TOKEN_LIMIT = "token_limit"
    STEP_LIMIT = "step_limit"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class Answer:
    text: str
    ending: Ending
    stop_reason: str | None
    steps: int
    input_tokens: int
    output_tokens: int


ToolListener = Callable[[str, Mapping[str, Any], ToolOutcome], None]
TextListener = Callable[[str], None]


class Agent:
    """The loop model -> tools -> model, with the history of the conversation."""

    def __init__(
        self,
        client: AsyncAnthropic,
        session: ToolSession,
        *,
        model: str,
        max_tokens: int,
        max_steps: int,
        max_tool_result_chars: int,
        on_tool: ToolListener = lambda name, arguments, outcome: None,
        on_text: TextListener = lambda text: None,
    ) -> None:
        self._client = client
        self._session = session
        self._model = model
        self._max_tokens = max_tokens
        self._max_steps = max_steps
        self._max_tool_result_chars = max_tool_result_chars
        self._on_tool = on_tool
        self._on_text = on_text
        self._system = f"{ROLE}\n{session.instructions}".strip()
        self._tools = to_api_tools(session.tools)
        self._history: list[MessageParam] = []

    @property
    def history(self) -> tuple[MessageParam, ...]:
        return tuple(self._history)

    def reset(self) -> None:
        self._history.clear()

    async def ask(self, question: str) -> Answer:
        """Answers one question.

        The history keeps the question only together with a usable answer. Otherwise the whole
        question is taken back: the API rejects a history with unanswered tool calls.
        """
        start = len(self._history)
        self._history.append({"role": "user", "content": question})
        answered = False
        try:
            answer, content = await self._run()
            finished = answer.ending in (Ending.DONE, Ending.TOKEN_LIMIT)
            answered = finished and bool(content) and content[-1].type == "text"
            return answer
        finally:
            if not answered:
                del self._history[start:]

    async def _run(self) -> tuple[Answer, Sequence[ContentBlock]]:
        input_tokens = output_tokens = 0
        step = 0
        while True:
            step += 1
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=self._max_tokens,
                system=self._system,
                tools=self._tools,
                messages=self._history,
            )
            input_tokens += response.usage.input_tokens
            output_tokens += response.usage.output_tokens
            self._history.append({"role": "assistant", "content": response.content})
            text = _text(response.content)
            calls = [block for block in response.content if block.type == "tool_use"]

            match response.stop_reason:
                case "tool_use" if calls and step < self._max_steps:
                    if text:
                        self._on_text(text)
                    await self._run_tools(calls)
                    continue
                case "tool_use" if calls:
                    ending = Ending.STEP_LIMIT
                    logger.warning("step limit %s reached", self._max_steps)
                case "end_turn":
                    ending = Ending.DONE
                case "max_tokens":
                    ending = Ending.TOKEN_LIMIT
                case other:
                    ending = Ending.STOPPED
                    logger.warning("unexpected stop reason: %s", other)
            answer = Answer(
                text=text,
                ending=ending,
                stop_reason=response.stop_reason,
                steps=step,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
            return answer, response.content

    async def _run_tools(self, calls: Sequence[ToolUseBlock]) -> None:
        """Runs the calls in parallel; results go back in one message, in the order of calls."""
        outcomes = await asyncio.gather(*(self._run_tool(call) for call in calls))
        for call, outcome in zip(calls, outcomes, strict=True):
            self._on_tool(call.name, call.input, outcome)
        self._history.append(
            {
                "role": "user",
                "content": [
                    to_api_result(call.id, outcome, max_chars=self._max_tool_result_chars)
                    for call, outcome in zip(calls, outcomes, strict=True)
                ],
            }
        )

    async def _run_tool(self, call: ToolUseBlock) -> ToolOutcome:
        try:
            return await self._session.call(call.name, call.input)
        except Exception as error:
            logger.warning("tool %s failed: %s: %s", call.name, type(error).__name__, error)
            return FAILED_CALL


def _text(content: Sequence[ContentBlock]) -> str:
    return "\n".join(block.text for block in content if block.type == "text").strip()
