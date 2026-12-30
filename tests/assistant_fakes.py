"""Fakes for the console assistant: the Messages API over SSE and an MCP session."""

import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx2
from anthropic import AsyncAnthropic
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, Prompt, PromptArgument, Tool

from pool_prices.assistant.agent import Agent, Limits
from pool_prices.assistant.pricing import ModelPrices
from pool_prices.assistant.session import ResourceInfo, ResourceText, ToolOutcome

KEY = "sk-ant-s3cr3t"
THINKING = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}
# One token of each kind costs a different power of ten.
PRICES = ModelPrices(
    input=Decimal("1"), output=Decimal("10"), cache_write=Decimal("100"), cache_read=Decimal("1000")
)


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def call(id_: str, name: str = "find_tokens", **arguments: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": id_, "name": name, "input": arguments}


def reply(
    *content: dict[str, Any],
    stop: str | None = None,
    tokens: tuple[int, int] = (10, 5),
    cache: tuple[int, int] = (0, 0),
) -> dict[str, Any]:
    """A response; `tokens` are (input, output), `cache` is (written, read)."""
    uses_tools = any(block["type"] == "tool_use" for block in content)
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "fake",
        "content": list(content),
        "stop_reason": stop or ("tool_use" if uses_tools else "end_turn"),
        "stop_sequence": None,
        "usage": {
            "input_tokens": tokens[0],
            "output_tokens": tokens[1],
            "cache_creation_input_tokens": cache[0],
            "cache_read_input_tokens": cache[1],
        },
    }


def event(type_: str, **data: Any) -> bytes:
    return f"event: {type_}\ndata: {json.dumps({'type': type_, **data})}\n\n".encode()


def halves(value: str) -> tuple[str, str]:
    return value[: len(value) // 2], value[len(value) // 2 :]


def sse(message: dict[str, Any]) -> list[bytes]:
    """The events of a response. Texts and tool arguments arrive in two pieces."""
    usage = message["usage"]
    start = {**message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 1}}
    events = [event("message_start", message=start)]
    for index, block in enumerate(message["content"]):
        match block["type"]:
            case "text":
                empty = {**block, "text": ""}
                deltas = [{"type": "text_delta", "text": part} for part in halves(block["text"])]
            case "tool_use":
                empty = {**block, "input": {}}
                deltas = [
                    {"type": "input_json_delta", "partial_json": part}
                    for part in halves(json.dumps(block["input"]))
                ]
            case _:
                empty = {**block, "signature": ""}
                deltas = [{"type": "signature_delta", "signature": block["signature"]}]
        events.append(event("content_block_start", index=index, content_block=empty))
        events += [event("content_block_delta", index=index, delta=delta) for delta in deltas]
        events.append(event("content_block_stop", index=index))
    stop = {"stop_reason": message["stop_reason"], "stop_sequence": None}
    events.append(
        event("message_delta", delta=stop, usage={"output_tokens": usage["output_tokens"]})
    )
    events.append(event("message_stop"))
    return events


@dataclass
class Broken:
    """A stream that ends with an error after the first `after` events of `message`."""

    message: dict[str, Any]
    after: int
    error: str | Exception = "overloaded_error"


@dataclass
class Failure:
    """An HTTP error instead of a stream."""

    status: int
    headers: dict[str, str] = field(default_factory=dict)


Step = dict[str, Any] | Broken | Failure


class FakeApi:
    """Answers Messages requests from a script and keeps the request bodies."""

    def __init__(self, *script: Step) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        step = self.script.pop(0)
        if isinstance(step, Failure):
            error = {"type": "some_error", "message": "credit balance is too low"}
            return httpx2.Response(
                step.status, json={"type": "error", "error": error}, headers=step.headers
            )
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=self.stream(step)
        )

    async def stream(self, step: dict[str, Any] | Broken) -> AsyncIterator[bytes]:
        if not isinstance(step, Broken):
            for part in sse(step):
                yield part
            return
        for part in sse(step.message)[: step.after]:
            yield part
        if isinstance(step.error, Exception):
            raise step.error
        yield event("error", error={"type": step.error, "message": "Try later"})

    def transport(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self))

    def client(self, max_retries: int = 0) -> AsyncAnthropic:
        return AsyncAnthropic(api_key=KEY, http_client=self.transport(), max_retries=max_retries)

    def messages(self, request: int) -> list[dict[str, Any]]:
        """Messages of a request without the cache marks."""
        return [
            {**m, "content": [without_mark(block) for block in m["content"]]}
            for m in self.requests[request]["messages"]
        ]


def without_mark(block: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in block.items() if key != "cache_control"}


def question(value: str) -> dict[str, Any]:
    return {"role": "user", "content": [text(value)]}


class FakeSession:
    instructions = "SERVER RULES"
    tools = (
        Tool(name="get_route", description="Route", input_schema={"type": "object"}),
        Tool(name="find_tokens", description="Find", input_schema={"type": "object"}),
    )

    def __init__(self, **outcomes: ToolOutcome | Exception) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.prompt_calls: list[tuple[str, dict[str, str]]] = []

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        self.calls.append((name, dict(arguments)))
        outcome = self.outcomes.get(name, ToolOutcome("ok"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def list_prompts(self) -> list[Prompt]:
        arguments = [
            PromptArgument(name="token", description="Symbol", required=True),
            PromptArgument(name="note", description="Any", required=False),
        ]
        return [Prompt(name="compare", description="Compare chains", arguments=arguments)]

    async def get_prompt(self, name: str, arguments: Mapping[str, str]) -> str:
        self.prompt_calls.append((name, dict(arguments)))
        if arguments["token"] == "bad":
            raise MCPError(INVALID_PARAMS, "token must be a symbol")
        return f"Compare {arguments['token']}"

    async def list_resources(self) -> list[ResourceInfo]:
        return [ResourceInfo("test://card/{id}", "Card", "What is\n    known")]

    async def read_resource(self, uri: str) -> ResourceText:
        match uri:
            case "test://card/1":
                return ResourceText(uri, '{"symbol": "WETH"}', {"symbol": "WETH"})
            case "test://slow":
                raise TimeoutError
            case "test://dead":
                raise ConnectionError("s3cr3t")
        raise MCPError(INVALID_PARAMS, "Unknown resource")


class Recorder:
    """A listener that keeps everything in the order it was shown."""

    def __init__(self) -> None:
        self.text = ""
        self.events: list[Any] = []

    def on_text(self, chunk: str) -> None:
        self.text += chunk
        self.events.append(chunk)

    def on_call(self, name: str, arguments: Mapping[str, Any]) -> None:
        self.events.append(("call", name, dict(arguments)))

    def on_result(self, name: str, outcome: ToolOutcome) -> None:
        self.events.append(("result", name, outcome.text))


LIMITS: dict[str, Any] = {
    "tokens": 100,
    "steps": 5,
    "seconds": 30.0,
    "usd": Decimal(1),
    "tool_result_chars": 1_000,
    "compact_keep_questions": 100,
    "compact_min_chars": 1,
}


def make_agent(
    api: FakeApi,
    session: Any = None,
    listener: Any = None,
    *,
    max_retries: int = 0,
    cache: bool = True,
    **limits: Any,
) -> Agent:
    return Agent(
        api.client(max_retries),
        session or FakeSession(),
        listener or Recorder(),
        model="fake-model",
        prices=PRICES,
        limits=Limits(**{**LIMITS, **limits}),
        prompt_cache=cache,
    )
