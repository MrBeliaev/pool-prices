from collections.abc import Iterable

from anthropic.types import ToolParam, ToolResultBlockParam
from mcp.types import Tool

from pool_prices.assistant.session import ToolOutcome


def to_api_tools(tools: Iterable[Tool]) -> list[ToolParam]:
    return [
        ToolParam(
            name=tool.name, description=tool.description or "", input_schema=tool.input_schema
        )
        for tool in sorted(tools, key=lambda tool: tool.name)
    ]


def to_api_result(
    tool_use_id: str, outcome: ToolOutcome, *, max_chars: int
) -> ToolResultBlockParam:
    return ToolResultBlockParam(
        type="tool_result",
        tool_use_id=tool_use_id,
        content=shorten(outcome.text, max_chars),
        is_error=outcome.is_error,
    )


def shorten(text: str, max_chars: int) -> str:
    """Cuts the middle out of a long text.

    The end stays, because quotes and routes carry `block_number` and `warnings` there.
    """
    if len(text) <= max_chars:
        return text
    tail = max_chars // 4
    head = max_chars - tail
    removed = len(text) - max_chars
    return f"{text[:head]}\n[... {removed} characters removed ...]\n{text[-tail:]}"
