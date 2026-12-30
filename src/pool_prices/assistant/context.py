from collections.abc import Sequence
from typing import Any, cast

from anthropic.types import (
    CacheControlEphemeralParam,
    MessageParam,
    TextBlockParam,
    ToolParam,
)

from pool_prices.assistant.session import ResourceText

CACHE_MARK: CacheControlEphemeralParam = {"type": "ephemeral"}
OMITTED = "[result omitted: it belongs to an old question, call the tool again if needed]"


def question_message(question: str, attached: Sequence[ResourceText] = ()) -> MessageParam:
    """A question of the user, after the resources that the user attached to it."""
    texts = [f'<resource uri="{item.uri}">\n{item.text}\n</resource>' for item in attached]
    return {
        "role": "user",
        "content": [{"type": "text", "text": text} for text in (*texts, question)],
    }


def system_blocks(text: str, *, cache: bool) -> list[TextBlockParam]:
    block: TextBlockParam = {"type": "text", "text": text}
    if cache:
        block["cache_control"] = CACHE_MARK
    return [block]


def mark_tools(tools: Sequence[ToolParam], *, cache: bool) -> list[ToolParam]:
    marked = list(tools)
    if cache and marked:
        marked[-1] = {**marked[-1], "cache_control": CACHE_MARK}
    return marked


def mark_history(history: Sequence[MessageParam], *, cache: bool) -> list[MessageParam]:
    """A copy with a mark on the last block.

    The history itself stays without marks: a request may have only four of them.
    """
    messages = list(history)
    if cache and messages:
        *before, last = cast(list[Any], messages[-1]["content"])
        marked = {**messages[-1], "content": [*before, {**last, "cache_control": CACHE_MARK}]}
        messages[-1] = cast(MessageParam, marked)
    return messages


def compact(
    history: Sequence[MessageParam], *, keep_questions: int, min_chars: int
) -> list[MessageParam] | None:
    """The history with the tool results of old questions replaced by a short note.

    Returns None when that would free less than `min_chars`: every change of the history makes
    the cache useless once, so small savings are not worth it.

    Thinking blocks are valid only after the exact history that produced them, so they are
    removed as well. Call this between questions, never between a tool call and its result.
    """
    starts = [index for index, message in enumerate(history) if _is_question(message)]
    if len(starts) <= keep_questions:
        return None
    border = starts[-keep_questions] if keep_questions else len(history)
    freed = sum(
        len(block["content"]) - len(OMITTED)
        for message in history[:border]
        for block in _tool_results(message)
    )
    if freed < min_chars:
        return None
    return [
        _without_results(message) if index < border else _without_thinking(message)
        for index, message in enumerate(history)
    ]


def _is_question(message: MessageParam) -> bool:
    return message["role"] == "user" and not _tool_results(message)


def _tool_results(message: MessageParam) -> list[Any]:
    if message["role"] != "user":
        return []
    blocks = cast(list[Any], message["content"])
    return [block for block in blocks if block["type"] == "tool_result"]


def _without_results(message: MessageParam) -> MessageParam:
    results = _tool_results(message)
    if not results:
        return _without_thinking(message)
    omitted: list[Any] = [{**block, "content": OMITTED} for block in results]
    return {"role": "user", "content": omitted}


def _without_thinking(message: MessageParam) -> MessageParam:
    if message["role"] != "assistant":
        return message
    blocks = cast(list[Any], message["content"])
    kept = [block for block in blocks if block.type not in ("thinking", "redacted_thinking")]
    return {"role": "assistant", "content": kept}
