"""Console assistant: cost, prompt cache, streaming, retries, budgets, loops and history size."""

import asyncio
import io
import json
import os
import signal
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from anthropic import APIConnectionError, APIStatusError
from pydantic import ValidationError

from pool_prices.assistant import cli
from pool_prices.assistant.agent import Ending
from pool_prices.assistant.cli import Console
from pool_prices.assistant.context import OMITTED
from pool_prices.assistant.pricing import (
    ModelPrices,
    UnknownModelError,
    Usage,
    prices_of,
    request_cost,
)
from pool_prices.assistant.session import ToolOutcome
from pool_prices.assistant.settings import DEFAULT_PRICES, AssistantSettings
from tests.assistant_fakes import (
    KEY,
    THINKING,
    Broken,
    Failure,
    FakeApi,
    FakeSession,
    Recorder,
    call,
    make_agent,
    question,
    reply,
    text,
)

M = 1_000_000


@pytest.fixture(autouse=True)
def settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(AssistantSettings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith(("ASSISTANT_", "ANTHROPIC_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)


@pytest.fixture
def sdk_pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Pauses between the retries of the SDK, without waiting."""
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr("anthropic._base_client.anyio.sleep", sleep)
    return pauses


# --- cost ---


@pytest.mark.parametrize(
    ("usage", "dollars"),
    [
        (Usage(input=M), "2"),
        (Usage(output=M), "10"),
        (Usage(cache_write=M), "2.5"),
        (Usage(cache_read=M), "0.1"),
        (Usage(input=M, output=M, cache_write=M, cache_read=M), "14.6"),
        (Usage(), "0"),
    ],
)
def test_every_kind_of_token_has_its_price(usage: Usage, dollars: str) -> None:
    prices = prices_of("claude-sonnet-5-5", DEFAULT_PRICES)

    assert request_cost(usage, prices) == Decimal(dollars)


@pytest.mark.parametrize(
    ("usage", "dollars"),
    [
        (Usage(input=100_000), "0.01"),
        (Usage(input=100_001), "0.0500005"),
        (Usage(input=1, cache_read=100_000), "0.0050005"),
        (Usage(cache_write=100_001), "0.062500625"),
        (Usage(input=1, output=200_000), "0.1000001"),
    ],
)
def test_long_prompt_of_haiku_costs_more(usage: Usage, dollars: str) -> None:
    prices = prices_of("claude-haiku-5-5", DEFAULT_PRICES)

    assert request_cost(usage, prices) == Decimal(dollars)


def test_unknown_model_is_an_error_and_not_free() -> None:
    with pytest.raises(UnknownModelError, match="claude-new.*ASSISTANT_PRICES"):
        prices_of("claude-new", DEFAULT_PRICES)


def test_unknown_model_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_MODEL", "claude-new")
    monkeypatch.setattr("sys.argv", ["pool-prices-assistant"])
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)

    with pytest.raises(SystemExit, match="claude-new"):
        cli.main()


def test_prices_from_the_environment_extend_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    new = {"input": "3", "output": 4, "cache_write": 5, "cache_read": 0.6}
    monkeypatch.setenv("ASSISTANT_PRICES", json.dumps({"claude-new": new}))

    prices = AssistantSettings().prices

    assert prices["claude-new"] == ModelPrices.model_validate(new)
    assert prices["claude-sonnet-5-5"] == DEFAULT_PRICES["claude-sonnet-5-5"]


def test_incomplete_prices_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_PRICES", '{"claude-new": {"input": 1, "output": 1}}')

    with pytest.raises(ValidationError, match="cache_write"):
        AssistantSettings()


async def test_steps_are_summed_for_the_question_and_the_session() -> None:
    api = FakeApi(
        reply(call("t1"), tokens=(1, 2), cache=(3, 4)),
        reply(text("a"), tokens=(5, 6), cache=(7, 8)),
        reply(text("b"), tokens=(1, 0)),
    )
    agent = make_agent(api)

    first = await agent.ask("one")
    agent.reset()
    second = await agent.ask("two")

    assert first.spent.usage == Usage(input=6, output=8, cache_write=10, cache_read=12)
    assert first.spent.cost == Decimal(6 + 8 * 10 + 10 * 100 + 12 * 1000) / M
    assert second.spent.cost == Decimal(1) / M
    assert agent.spent == first.spent + second.spent


# --- prompt cache ---


def marks(value: Any) -> int:
    """How many cache marks there are anywhere in a request."""
    if isinstance(value, dict):
        return ("cache_control" in value) + sum(marks(item) for item in value.values())
    return sum(marks(item) for item in value) if isinstance(value, list) else 0


def long_script() -> FakeApi:
    return FakeApi(
        reply(call("t1", query="weth"), call("t2", query="usdc")),
        reply(call("t3", "get_route")),
        reply(text("done")),
        reply(text("again")),
    )


async def test_marks_are_on_the_last_tool_the_system_and_the_last_message() -> None:
    api = long_script()
    agent = make_agent(api)

    await agent.ask("one")
    await agent.ask("two")

    assert len(api.requests) == 4
    for request in api.requests:
        assert [tool["name"] for tool in request["tools"]] == ["find_tokens", "get_route"]
        assert "cache_control" in request["tools"][-1]
        assert request["system"][-1]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" in request["messages"][-1]["content"][-1]
        assert marks(request) == 3


async def test_every_request_continues_the_previous_one() -> None:
    """Any difference in the prefix would make the cache useless."""
    api = long_script()
    agent = make_agent(api)

    await agent.ask("one")
    await agent.ask("two")

    for index in range(1, len(api.requests)):
        before, after = api.messages(index - 1), api.messages(index)
        assert after[: len(before)] == before
        assert api.requests[index]["tools"] == api.requests[0]["tools"]
        assert api.requests[index]["system"] == api.requests[0]["system"]


async def test_switch_removes_every_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    api = long_script()
    monkeypatch.setenv("ASSISTANT_PROMPT_CACHE", "false")

    await make_agent(api, cache=AssistantSettings().prompt_cache).ask("one")

    assert marks(api.requests) == 0


# --- streaming ---


async def test_text_is_shown_in_pieces_and_calls_as_a_whole() -> None:
    api = FakeApi(reply(text("Look"), call("t1", query="usdc")), reply(text("Done")))
    shown = Recorder()

    await make_agent(api, listener=shown).ask("q")

    assert shown.events == [
        "Lo",
        "ok",
        "\n",
        ("call", "find_tokens", {"query": "usdc"}),
        ("result", "find_tokens", "ok"),
        "Do",
        "ne",
        "\n",
    ]


class Hanging(FakeApi):
    """The first response stops in the middle of the text and never goes on."""

    def __init__(self, *script: Any) -> None:
        super().__init__(*script)
        self.hangs = asyncio.Event()

    async def stream(self, step: Any) -> Any:
        async for part in super().stream(step):
            yield part
            if len(self.requests) == 1 and b"text_delta" in part:
                self.hangs.set()
                await asyncio.sleep(60)


async def test_interrupted_answer_is_paid_but_not_remembered() -> None:
    api = Hanging(reply(text("The price"), tokens=(7, 100)), reply(text("ok")))
    shown = Recorder()
    agent = make_agent(api, listener=shown)

    task = asyncio.create_task(agent.ask("one"))
    await asyncio.wait_for(api.hangs.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert shown.text == "The "
    assert agent.history == ()
    assert agent.spent.usage.input == 7
    await agent.ask("two")
    assert api.messages(1) == [question("two")]


async def test_ctrl_c_interrupts_the_answer_and_not_the_chat() -> None:
    api = Hanging(reply(text("The price")), reply(text("fine")))
    out = io.StringIO()
    console = Console(out)
    agent = make_agent(api, listener=console)
    before = signal.getsignal(signal.SIGINT)

    async def press() -> None:
        await api.hangs.wait()
        os.kill(os.getpid(), signal.SIGINT)

    async with asyncio.timeout(10):
        await asyncio.gather(cli.answer(agent, "one", console), press())
        await cli.answer(agent, "two", console)

    assert "The \n[interrupted]\n  [session $" in out.getvalue()
    assert "fine" in out.getvalue()
    assert signal.getsignal(signal.SIGINT) is before


async def test_cancelling_the_chat_itself_is_not_swallowed() -> None:
    api = Hanging(reply(text("The price")))
    console = Console(io.StringIO())

    task = asyncio.create_task(cli.answer(make_agent(api, listener=console), "one", console))
    await asyncio.wait_for(api.hangs.wait(), 5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# --- retries of the API ---


@pytest.mark.parametrize("status", [429, 500, 529])
async def test_overload_is_retried(status: int, sdk_pauses: list[float]) -> None:
    api = FakeApi(Failure(status), reply(text("ok")))

    answer = await make_agent(api, max_retries=2).ask("q")

    assert (answer.text, answer.steps) == ("ok", 1)
    assert len(api.requests) == 2 and len(sdk_pauses) == 1


async def test_pause_asked_by_the_server_is_respected(sdk_pauses: list[float]) -> None:
    api = FakeApi(Failure(429, {"retry-after": "17"}), reply(text("ok")))

    await make_agent(api, max_retries=2).ask("q")

    assert sdk_pauses == [17]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_wrong_request_is_not_retried(status: int, sdk_pauses: list[float]) -> None:
    api = FakeApi(Failure(status))

    with pytest.raises(APIStatusError):
        await make_agent(api, max_retries=2).ask("q")

    assert len(api.requests) == 1 and sdk_pauses == []


@pytest.mark.parametrize("error", ["overloaded_error", httpx2.ReadError("connection lost")])
async def test_stream_broken_before_the_text_is_retried(error: Any) -> None:
    broken = Broken(reply(THINKING, text("ok"), tokens=(10, 5)), after=2, error=error)
    api = FakeApi(broken, reply(text("ok"), tokens=(10, 5)))
    shown = Recorder()

    answer = await make_agent(api, listener=shown).ask("q")

    assert shown.text == "ok\n" and answer.steps == 1
    assert answer.spent.usage == Usage(input=20, output=6)


async def test_failed_connection_is_left_to_the_retries_of_the_sdk() -> None:
    class Offline(FakeApi):
        def __call__(self, request: httpx2.Request) -> httpx2.Response:
            self.requests.append({})
            raise httpx2.ConnectError("no network")

    api = Offline()
    with pytest.raises(APIConnectionError):
        await make_agent(api, max_retries=0).ask("q")

    assert len(api.requests) == 1


async def test_stream_broken_after_the_text_is_not_retried() -> None:
    api = FakeApi(Broken(reply(text("The price")), after=3))
    agent = make_agent(api)

    with pytest.raises(APIStatusError):
        await agent.ask("q")

    assert len(api.requests) == 1 and agent.history == ()


async def test_wrong_request_inside_a_stream_is_not_retried() -> None:
    api = FakeApi(Broken(reply(text("x")), after=1, error="invalid_request_error"))

    with pytest.raises(APIStatusError):
        await make_agent(api).ask("q")

    assert len(api.requests) == 1


async def test_stream_that_always_breaks_is_given_up() -> None:
    api = FakeApi(*(Broken(reply(text("x")), 1, httpx2.ReadError("lost")) for _ in range(3)))

    with pytest.raises(APIConnectionError):
        await make_agent(api).ask("q")

    assert api.script == []


def test_client_is_configured_from_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSISTANT_API_MAX_RETRIES", "7")
    monkeypatch.setenv("ASSISTANT_API_TIMEOUT_SECONDS", "12")

    client = cli.api_client(AssistantSettings())

    assert client.api_key == KEY and client.max_retries == 7
    assert isinstance(client.timeout, httpx2.Timeout)
    assert (client.timeout.read, client.timeout.connect) == (12, 5)


# --- budgets ---


async def test_cost_limit_stops_the_loop_before_the_tools() -> None:
    api = FakeApi(
        reply(call("t1"), tokens=(6, 0)), reply(call("t2"), tokens=(6, 0)), reply(text("next"))
    )
    session = FakeSession()
    agent = make_agent(api, session, usd=Decimal(10) / M)

    answer = await agent.ask("q")

    assert (answer.ending, answer.steps) == (Ending.COST_LIMIT, 2)
    assert answer.spent.cost == Decimal(12) / M
    assert len(session.calls) == 1 and agent.history == ()
    assert (await agent.ask("another")).ending is Ending.DONE


async def test_ready_answer_is_given_even_over_the_cost_limit() -> None:
    api = FakeApi(reply(text("ok"), tokens=(1_000, 0)))

    assert (await make_agent(api, usd=Decimal(1) / M).ask("q")).ending is Ending.DONE


class SlowSession(FakeSession):
    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        await asyncio.sleep(60)
        return ToolOutcome("late")


async def test_time_limit_stops_a_tool() -> None:
    agent = make_agent(FakeApi(reply(call("t1"), tokens=(7, 0))), SlowSession(), seconds=0.2)

    answer = await agent.ask("q")

    assert (answer.ending, answer.steps) == (Ending.TIME_LIMIT, 1)
    assert answer.spent.usage.input == 7 and answer.seconds >= 0.2
    assert agent.history == ()


async def test_time_limit_stops_a_stream() -> None:
    agent = make_agent(Hanging(reply(text("The price"))), seconds=0.2)

    assert (await agent.ask("q")).ending is Ending.TIME_LIMIT
    assert agent.history == ()


async def test_timeout_that_is_not_the_budget_is_not_hidden() -> None:
    class Failing(Recorder):
        def on_text(self, chunk: str) -> None:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        await make_agent(FakeApi(reply(text("x"))), listener=Failing()).ask("q")


# --- repeated calls ---


async def test_third_same_call_is_not_run_and_the_fourth_stops_the_loop() -> None:
    same = [
        reply(call(f"t{i}", "find_tokens", **arguments))
        for i, arguments in enumerate([{"a": 1, "b": 2}, {"b": 2, "a": 1}] * 2)
    ]
    api = FakeApi(*same)
    session = FakeSession()
    agent = make_agent(api, session, steps=10)

    answer = await agent.ask("q")

    assert len(session.calls) == 2
    [hint] = api.messages(3)[-1]["content"]
    assert hint["is_error"] and "already made" in hint["content"]
    assert (answer.ending, answer.steps) == (Ending.LOOP, 4)
    assert agent.history == ()


async def test_model_can_answer_after_the_hint() -> None:
    api = FakeApi(*(reply(call(f"t{i}")) for i in range(3)), reply(text("ok")))

    assert (await make_agent(api).ask("q")).ending is Ending.DONE


async def test_other_arguments_and_other_questions_are_not_repeats() -> None:
    api = FakeApi(
        *(reply(call(f"t{i}", query=str(i))) for i in range(4)),
        reply(text("ok")),
        *(reply(call(f"u{i}", query="0")) for i in range(2)),
        reply(text("ok")),
    )
    session = FakeSession()
    agent = make_agent(api, session, steps=10)

    await agent.ask("one")
    await agent.ask("two")

    assert len(session.calls) == 6


# --- size of the history ---


def questions(count: int) -> FakeApi:
    script = []
    for i in range(count):
        script += [reply(THINKING, call(f"t{i}")), reply(THINKING, text(f"answer {i}"))]
    return FakeApi(*script)


async def test_old_results_are_omitted_and_the_last_ones_are_kept() -> None:
    api = questions(4)
    session = FakeSession(find_tokens=ToolOutcome("R" * 500))
    agent = make_agent(api, session, compact_keep_questions=2, compact_min_chars=100)

    for i in range(4):
        await agent.ask(f"question {i}")

    sent = api.messages(6)  # the first request of the last question
    results = [m["content"][0] for m in sent if m["content"][0]["type"] == "tool_result"]
    assert [r["content"] for r in results] == [OMITTED, "R" * 500, "R" * 500]
    assert [r["tool_use_id"] for r in results] == ["t0", "t1", "t2"]
    kinds = [block["type"] for m in sent for block in m["content"]]
    assert kinds == ["text", "tool_use", "tool_result", "text"] * 3 + ["text"]
    assert [m["role"] for m in sent] == ["user", "assistant"] * 6 + ["user"]


async def test_thinking_stays_until_the_history_is_changed() -> None:
    """The API rejects thinking blocks after a changed history."""
    api = questions(3)
    agent = make_agent(api, compact_keep_questions=1, compact_min_chars=10_000)

    for i in range(3):
        await agent.ask(f"question {i}")

    assert sum(b["type"] == "thinking" for m in api.messages(4) for b in m["content"]) == 4


async def test_omitted_results_are_not_counted_again() -> None:
    api = questions(4)
    session = FakeSession(find_tokens=ToolOutcome("R" * 500))
    agent = make_agent(api, session, compact_keep_questions=1, compact_min_chars=600)

    for i in range(4):
        await agent.ask(f"question {i}")

    def omitted(request: int) -> int:
        return json.dumps(api.messages(request)).count("result omitted")

    assert [omitted(request) for request in (0, 2, 4, 6)] == [0, 0, 0, 2]


async def test_zero_questions_to_keep_omits_everything_old() -> None:
    api = questions(2)
    session = FakeSession(find_tokens=ToolOutcome("R" * 500))
    agent = make_agent(api, session, compact_keep_questions=0)

    await agent.ask("one")
    await agent.ask("two")

    assert "RRR" not in json.dumps(api.messages(2)) and "RRR" in json.dumps(api.messages(3))
