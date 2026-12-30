"""Console assistant: tool adapter, agent loop, MCP session and CLI. No real API or RPC calls.

The loop runs on the real Anthropic SDK with a fake HTTP transport, so the tests see the
requests exactly as the API would.
"""

import asyncio
import io
import json
import os
import signal
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from anthropic import APIStatusError
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Tool

from pool_prices import mcp_server
from pool_prices.assistant import cli
from pool_prices.assistant.agent import Answer, Ending
from pool_prices.assistant.cli import Console, LineReader
from pool_prices.assistant.commands import Commands
from pool_prices.assistant.pricing import Spending, Usage
from pool_prices.assistant.session import (
    ResourceText,
    SessionStartError,
    ToolOutcome,
    open_session,
)
from pool_prices.assistant.settings import AssistantSettings, server_environment
from pool_prices.assistant.tools import shorten, to_api_result, to_api_tools
from pool_prices.config import Settings
from tests.assistant_fakes import (
    KEY,
    PRICES,
    THINKING,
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


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """No dotenv file and no settings of the developer's shell."""
    monkeypatch.setitem(AssistantSettings.model_config, "env_file", None)
    for name in list(os.environ):
        if name.startswith(("ASSISTANT_", "ANTHROPIC_")):
            monkeypatch.delenv(name)


# --- adapter ---


async def test_tools_of_the_real_server_are_converted_without_losses() -> None:
    tools = await mcp_server.mcp.list_tools()

    converted = to_api_tools(tools)

    originals = {tool.name: tool for tool in tools}
    assert [tool["name"] for tool in converted] == sorted(originals)
    for tool in converted:
        original = originals[tool["name"]]
        assert set(tool) == {"name", "description", "input_schema"}
        assert tool["description"] == original.description
        assert tool["input_schema"] == original.input_schema


def test_tool_result_is_bound_to_its_call_and_keeps_the_error_flag() -> None:
    result = to_api_result("toolu_1", ToolOutcome("boom", is_error=True), max_chars=100)

    assert result == {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": "boom",
        "is_error": True,
    }


def test_shorten_keeps_both_ends() -> None:
    assert shorten("x" * 100, 100) == "x" * 100

    cut = shorten("HEAD" + "x" * 1_000 + "TAIL", 100)

    assert cut.startswith("HEAD") and cut.endswith("TAIL")
    assert "908 characters removed" in cut


def test_warnings_of_a_long_route_survive_shortening() -> None:
    body = {"best": {}, "alternatives": ["x" * 50] * 100, "warnings": [{"message": "FAKE TOKEN"}]}

    assert "FAKE TOKEN" in shorten(json.dumps(body), 1_000)


# --- loop ---


async def test_answer_without_tools() -> None:
    api = FakeApi(reply(text("Hello"), tokens=(7, 3)))

    answer = await make_agent(api).ask("hi")

    assert (answer.text, answer.ending, answer.stop_reason) == ("Hello", Ending.DONE, "end_turn")
    assert (answer.steps, answer.spent.usage) == (1, Usage(input=7, output=3))
    [request] = api.requests
    assert request["model"] == "fake-model" and request["max_tokens"] == 100
    assert request["stream"] is True
    assert api.messages(0) == [question("hi")]
    [system] = request["system"]
    assert "SERVER RULES" in system["text"] and "console assistant" in system["text"]


async def test_assistant_message_goes_back_whole_and_usage_is_summed() -> None:
    blocks = (THINKING, text("Looking"), call("t1", query="usdc"))
    api = FakeApi(reply(*blocks, tokens=(10, 5)), reply(text("Done"), tokens=(20, 7)))
    session = FakeSession(find_tokens=ToolOutcome("RESULT"))
    shown = Recorder()

    answer = await make_agent(api, session, shown).ask("q")

    assert session.calls == [("find_tokens", {"query": "usdc"})]
    asked, assistant, results = api.messages(1)
    assert asked == question("q")
    assert assistant == {"role": "assistant", "content": list(blocks)}
    assert results["role"] == "user"
    assert results["content"][0]["tool_use_id"] == "t1"
    assert results["content"][0]["content"] == "RESULT"
    assert results["content"][0]["is_error"] is False
    assert shown.text == "Looking\nDone\n"
    assert (answer.text, answer.steps) == ("Done", 2)
    assert answer.spent.usage == Usage(input=30, output=12)


async def test_calls_run_in_parallel_and_results_keep_the_order() -> None:
    """The first call waits for the second one: run one by one they would never finish."""
    second_started = asyncio.Event()
    finished: list[str] = []

    class Session(FakeSession):
        async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
            if arguments["query"] == "first":
                await second_started.wait()
            second_started.set()
            finished.append(arguments["query"])
            return ToolOutcome(arguments["query"])

    api = FakeApi(reply(call("t1", query="first"), call("t2", query="second")), reply(text("ok")))
    shown = Recorder()

    async with asyncio.timeout(5):
        await make_agent(api, Session(), shown).ask("q")

    assert finished == ["second", "first"]
    assert len(api.messages(1)) == 3
    results = api.messages(1)[2]["content"]
    assert [(r["tool_use_id"], r["content"]) for r in results] == [
        ("t1", "first"),
        ("t2", "second"),
    ]
    assert [e[2] for e in shown.events if e[0] == "result"] == ["first", "second"]


async def test_tool_error_reaches_the_model_with_its_text() -> None:
    api = FakeApi(reply(call("t1")), reply(text("Sorry")))
    session = FakeSession(find_tokens=ToolOutcome("unknown token", is_error=True))

    answer = await make_agent(api, session).ask("q")

    [result] = api.messages(1)[2]["content"]
    assert (result["content"], result["is_error"]) == ("unknown token", True)
    assert answer.ending is Ending.DONE


async def test_failed_call_hides_the_details_from_the_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = FakeApi(reply(call("t1"), call("t2", "list_chains")), reply(text("Sorry")))
    session = FakeSession(
        find_tokens=RuntimeError("pipe 42 closed"), list_chains=ToolOutcome("[1]")
    )

    await make_agent(api, session).ask("q")

    failed, fine = api.messages(1)[2]["content"]
    assert failed["is_error"] is True and failed["tool_use_id"] == "t1"
    assert "pipe 42" not in json.dumps(api.requests)
    assert (fine["content"], fine["is_error"]) == ("[1]", False)
    assert "find_tokens" in caplog.text and "pipe 42 closed" in caplog.text


async def test_long_result_is_shortened_for_the_model_only() -> None:
    api = FakeApi(reply(call("t1")), reply(text("ok")))
    shown = Recorder()

    await make_agent(api, FakeSession(find_tokens=ToolOutcome("x" * 5_000)), shown).ask("q")

    assert len(api.messages(1)[2]["content"][0]["content"]) < 1_100
    assert ("result", "find_tokens", "x" * 5_000) in shown.events


async def test_step_limit_stops_the_loop_without_running_useless_tools() -> None:
    api = FakeApi(*(reply(call(f"t{i}", query=str(i))) for i in range(3)))
    session = FakeSession()
    agent = make_agent(api, session, steps=3)

    answer = await agent.ask("q")

    assert (answer.ending, answer.steps) == (Ending.STEP_LIMIT, 3)
    assert len(api.requests) == 3 and len(session.calls) == 2
    assert agent.history == ()


async def test_cut_off_text_stays_in_the_history() -> None:
    api = FakeApi(reply(text("The price"), stop="max_tokens"), reply(text("is 5")))
    agent = make_agent(api)

    answer = await agent.ask("q")
    await agent.ask("continue")

    assert (answer.text, answer.ending) == ("The price", Ending.TOKEN_LIMIT)
    assert [m["role"] for m in api.messages(1)] == ["user", "assistant", "user"]


@pytest.mark.parametrize(
    "response",
    [
        reply(text("Let me"), call("t1"), stop="max_tokens"),
        reply(THINKING, stop="max_tokens"),
        reply(stop="end_turn"),
        reply(text("No"), stop="refusal"),
        reply(text("..."), stop="pause_turn"),
        reply(text("..."), stop="something_new"),
        reply(text("..."), stop="tool_use"),
    ],
)
async def test_unusable_response_ends_the_question_and_leaves_no_trace(
    response: dict[str, Any],
) -> None:
    api = FakeApi(reply(text("one")), response, reply(text("three")))
    session = FakeSession()
    agent = make_agent(api, session)
    await agent.ask("first")

    await agent.ask("second")
    await agent.ask("third")

    assert len(api.requests) == 3 and session.calls == []
    sent = api.messages(2)
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert [sent[0], sent[2]] == [question("first"), question("third")]


async def test_unknown_stop_reason_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    answer = await make_agent(FakeApi(reply(text("x"), stop="something_new"))).ask("q")

    assert (answer.ending, answer.stop_reason) == (Ending.STOPPED, "something_new")
    assert "something_new" in caplog.text


async def test_api_error_in_the_middle_takes_the_question_back() -> None:
    api = FakeApi(reply(call("t1")), Failure(500), reply(text("ok")))
    agent = make_agent(api)

    with pytest.raises(APIStatusError):
        await agent.ask("broken")
    await agent.ask("again")

    assert api.messages(2) == [question("again")]


async def test_history_goes_on_until_reset() -> None:
    api = FakeApi(*(reply(text(str(i))) for i in range(3)))
    agent = make_agent(api)

    await agent.ask("price on Base?")
    await agent.ask("and on mainnet?")
    agent.reset()
    await agent.ask("new")

    assert [m for m in api.messages(1) if m["role"] == "user"] == [
        question("price on Base?"),
        question("and on mainnet?"),
    ]
    assert api.messages(2) == [question("new")]


# --- MCP session ---


def small_server() -> MCPServer[Any]:
    server = MCPServer("small", instructions="Be careful")

    @server.tool()
    async def numbers() -> list[int]:
        """Several numbers."""
        return [8453, 1]

    @server.tool()
    async def nothing() -> None:
        """No content."""

    @server.tool()
    async def broken() -> str:
        """Always fails."""
        raise ToolError("unknown token")

    @server.tool()
    async def slow() -> str:
        """Never returns."""
        await asyncio.sleep(60)
        return "late"

    return server


async def test_session_gives_tools_instructions_and_results() -> None:
    async with open_session(small_server, timeout_seconds=5) as session:
        assert session.instructions == "Be careful"
        assert {tool.name for tool in session.tools} == {"numbers", "nothing", "broken", "slow"}

        numbers = await session.call("numbers", {})
        assert numbers.text.split() == ["8453", "1"] and not numbers.is_error
        assert numbers.structured == {"result": [8453, 1]}
        assert (await session.call("nothing", {})).text
        broken = await session.call("broken", {})
        assert broken.is_error and "unknown token" in broken.text


async def test_session_reads_every_page_of_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp.types import ListToolsResult

    pages = {
        None: ListToolsResult(
            tools=[Tool(name="a", input_schema={"type": "object"})], next_cursor="2"
        ),
        "2": ListToolsResult(tools=[Tool(name="b", input_schema={"type": "object"})]),
    }

    async def list_tools(self: Client, *, cursor: str | None = None) -> ListToolsResult:
        return pages[cursor]

    monkeypatch.setattr(Client, "list_tools", list_tools)

    async with open_session(small_server, timeout_seconds=5) as session:
        assert [tool.name for tool in session.tools] == ["a", "b"]


SERVER = """
import os, sys
from mcp.server.mcpserver import MCPServer

server = MCPServer("child", instructions="From the child")

@server.tool()
async def about() -> dict[str, str]:
    "Pid and environment."
    return {"pid": str(os.getpid()), **os.environ}

@server.tool()
async def die() -> str:
    "Kills the server."
    os._exit(1)

@server.tool()
async def hang() -> str:
    "Never returns."
    import asyncio
    await asyncio.sleep(60)
    return ""

print("server log line", file=sys.stderr, flush=True)
server.run(transport="stdio")
"""


def child_server(tmp_path: Path, env: dict[str, str], code: str = SERVER) -> Any:
    script = tmp_path / "server.py"
    script.write_text(code)
    log = (tmp_path / "stderr.log").open("w")
    parameters = StdioServerParameters(command=sys.executable, args=[str(script)], env=env)
    return stdio_client(parameters, errlog=log)


def is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_child_server_gets_its_settings_but_not_the_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("DATABASE_URL", "postgres://db")

    async with open_session(
        lambda: child_server(tmp_path, server_environment()), timeout_seconds=30
    ) as session:
        seen = (await session.call("about", {})).structured
        pid = int(seen["pid"])
        assert is_running(pid)

    assert seen["DATABASE_URL"] == "postgres://db"
    assert KEY not in json.dumps(seen)
    assert not is_running(pid)
    assert "server log line" in (tmp_path / "stderr.log").read_text()
    assert capfd.readouterr().out == ""


async def test_child_server_is_stopped_when_the_assistant_is_cancelled(tmp_path: Path) -> None:
    """Ctrl+C cancels the main task."""
    pids: list[int] = []
    started = asyncio.Event()

    async def work() -> None:
        async with open_session(lambda: child_server(tmp_path, {}), timeout_seconds=30) as session:
            pids.append(int((await session.call("about", {})).structured["pid"]))
            started.set()
            await session.call("hang", {})

    task = asyncio.create_task(work())
    async with asyncio.timeout(30):
        await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not is_running(pids[0])


async def test_dead_server_is_restarted_once_and_the_call_repeated(tmp_path: Path) -> None:
    async with open_session(lambda: child_server(tmp_path, {}), timeout_seconds=30) as session:
        first = int((await session.call("about", {})).structured["pid"])
        os.kill(first, signal.SIGKILL)

        pids = {
            int(outcome.structured["pid"])
            for outcome in await asyncio.gather(*(session.call("about", {}) for _ in range(3)))
        }

    assert len(pids) == 1 and first not in pids
    assert not any(is_running(pid) for pid in (first, *pids))


async def test_call_that_kills_the_server_twice_fails_and_the_next_one_works(
    tmp_path: Path,
) -> None:
    starts = 0

    def connect() -> Any:
        nonlocal starts
        starts += 1
        return child_server(tmp_path, {})

    api = FakeApi(reply(call("t1", "die")), reply(call("t2", "about")), reply(text("ok")))
    async with open_session(connect, timeout_seconds=30) as session:
        async with asyncio.timeout(30):
            answer = await make_agent(api, session, tool_result_chars=100_000).ask("q")

    failed, fine = (message["content"][0] for message in api.messages(2)[2::2])
    assert failed["is_error"] and "failed" in failed["content"]
    assert not fine["is_error"] and "pid" in fine["content"]
    assert answer.ending is Ending.DONE
    assert starts == 3  # at first, for the repeated call and for the next tool


async def test_server_that_cannot_be_restarted_is_a_failed_call(tmp_path: Path) -> None:
    codes = [SERVER, "raise SystemExit(1)"]
    api = FakeApi(reply(call("t1", "die")), reply(text("Sorry")))
    async with open_session(
        lambda: child_server(tmp_path, {}, code=codes.pop(0)), timeout_seconds=30
    ) as session:
        async with asyncio.timeout(30):
            answer = await make_agent(api, session).ask("q")

    assert api.messages(1)[2]["content"][0]["is_error"]
    assert answer.text == "Sorry" and codes == []


async def test_slow_tool_is_reported_as_slow_and_the_server_is_kept(tmp_path: Path) -> None:
    api = FakeApi(reply(call("t1", "hang")), reply(text("Sorry")))
    async with open_session(lambda: child_server(tmp_path, {}), timeout_seconds=3) as session:
        before = (await session.call("about", {})).structured["pid"]
        await make_agent(api, session).ask("q")
        after = (await session.call("about", {})).structured["pid"]

    [result] = api.messages(1)[2]["content"]
    assert (result["content"], result["is_error"]) == ("The tool did not respond in time.", True)
    assert before == after


async def test_server_that_does_not_start_is_reported(tmp_path: Path) -> None:
    with pytest.raises(SessionStartError):
        async with open_session(
            lambda: child_server(tmp_path, {}, code="raise SystemExit(1)"), timeout_seconds=30
        ):
            pytest.fail("must not open")


# --- settings ---


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)

    settings = AssistantSettings()

    assert settings.model == "claude-haiku-5-5"
    assert settings.max_steps == 10
    assert KEY not in repr(settings)


def test_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("ASSISTANT_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("ASSISTANT_MAX_TOKENS", "500")
    monkeypatch.setenv("ASSISTANT_MAX_STEPS", "3")
    monkeypatch.setenv("ASSISTANT_MAX_TOOL_RESULT_CHARS", "2000")

    settings = AssistantSettings()

    assert (settings.model, settings.max_tokens) == ("claude-sonnet-5-5", 500)
    assert (settings.max_steps, settings.max_tool_result_chars) == (3, 2_000)


def test_server_environment_prefers_the_shell_to_the_dotenv_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dotenv = tmp_path / "settings.env"
    dotenv.write_text(f"DATABASE_URL=from-file\nCHAINS=[]\nANTHROPIC_API_KEY={KEY}\nOTHER=1\n")
    monkeypatch.setitem(Settings.model_config, "env_file", str(dotenv))
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    monkeypatch.setenv("DATABASE_URL", "from-shell")

    assert server_environment() == {"DATABASE_URL": "from-shell", "CHAINS": "[]"}


# --- console ---


def token(symbol: str) -> dict[str, str]:
    return {"symbol": symbol}


BEST = {
    "amount_in_decimals": "1",
    "amount_out_decimals": "1993.5",
    "token_in": token("WETH"),
    "token_out": token("USDC"),
}


@pytest.mark.parametrize(
    ("outcome", "line"),
    [
        (ToolOutcome("", structured={"tokens": [1, 2, 3], "hidden_suspicious": 1}), "3 tokens, 1 "),
        (ToolOutcome("", structured={"tokens": [1], "hidden_suspicious": 0}), "1 token, 0 hidden"),
        (ToolOutcome("", structured={"best": BEST, "warnings": []}), "1 WETH = 1993.5 USDC"),
        (ToolOutcome("", structured={"best": BEST, "warnings": [1]}), "USDC, 1 warning"),
        (ToolOutcome("unknown token", is_error=True), "error: unknown token"),
        (ToolOutcome("8453\n1", structured={"result": [8453, 1]}), "8453 1"),
        (ToolOutcome("y" * 500), "y..."),
    ],
)
def test_summary_is_one_short_line(outcome: ToolOutcome, line: str) -> None:
    summary = cli.summarize(outcome)

    assert line in summary
    assert "\n" not in summary and len(summary) < 140


def test_tool_line_shortens_addresses() -> None:
    out = io.StringIO()
    arguments = {"chain_id": 1, "token_in": "0x" + "a" * 36 + "beef", "query": "usdc"}

    console = Console(out)
    console.on_call("get_route", arguments)
    console.on_result("get_route", ToolOutcome("ok"))

    assert out.getvalue() == (
        "  get_route(chain_id=1, token_in=0xaaaa...beef, query=usdc)\n  get_route -> ok\n"
    )


def test_color_only_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    colored, plain = Terminal(), io.StringIO()
    Console(colored).note("x")
    Console(plain).note("x")
    assert "\x1b[" in colored.getvalue() and "\x1b[" not in plain.getvalue()

    monkeypatch.setenv("NO_COLOR", "1")
    quiet = Terminal()
    Console(quiet).note("x")
    assert "\x1b[" not in quiet.getvalue()


@pytest.mark.parametrize(
    ("ending", "expected"),
    [
        (Ending.TOKEN_LIMIT, "cut off"),
        (Ending.STEP_LIMIT, "step limit"),
        (Ending.TIME_LIMIT, "time limit"),
        (Ending.COST_LIMIT, "cost limit"),
        (Ending.LOOP, "repeating the same tool call"),
        (Ending.STOPPED, "stop reason: refusal"),
    ],
)
def test_unfinished_answer_is_named_as_such(ending: Ending, expected: str) -> None:
    out = io.StringIO()

    spent = Spending(Usage(input=10, output=5, cache_write=3, cache_read=4), Decimal("0.01234"))
    Console(out).end(Answer("", ending, "refusal", 1, 2.5, spent), spent + spent)

    assert expected in out.getvalue()
    assert (
        "[1 step, 2.5 s | tokens: 10 in, 3 cache write, 4 cache read, 5 out | "
        "$0.0123, session $0.0247]"
    ) in out.getvalue()


def test_open_line_is_ended_before_a_note() -> None:
    out = io.StringIO()
    console = Console(out)

    console.on_text("cut o")
    console.note("note")
    console.on_text("whole\n")
    console.note("note")

    assert out.getvalue() == "cut o\n  note\nwhole\n  note\n"


@asynccontextmanager
async def typed(data: bytes) -> AsyncIterator[LineReader]:
    read_end, write_end = os.pipe()
    os.write(write_end, data)
    os.close(write_end)
    try:
        yield LineReader(read_end)
    finally:
        os.close(read_end)


async def test_reader_splits_lines_and_ends_with_none() -> None:
    async with typed("цена?\n  b  \nlast".encode()) as reader:
        assert [await reader.read() for _ in range(5)] == ["цена?", "b", "last", None, None]


async def test_reader_accepts_a_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "questions.txt"
    path.write_text("one\ntwo\n")
    with path.open("rb") as file:
        reader = LineReader(file.fileno())
        assert [await reader.read() for _ in range(3)] == ["one", "two", None]


async def test_waiting_for_input_can_be_cancelled() -> None:
    read_end, write_end = os.pipe()
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await LineReader(read_end).read()
    finally:
        os.close(read_end)
        os.close(write_end)


async def run_chat(typed_text: str, api: FakeApi, session: FakeSession | None = None) -> str:
    out = io.StringIO()
    async with typed(typed_text.encode()) as reader:
        console = Console(out)
        agent = make_agent(api, listener=console)
        await cli.chat(agent, Commands(session or FakeSession(), console), reader, console)
    return out.getvalue()


@pytest.mark.parametrize("ending", ["", "\n", "/exit\n", "/quit\n"])
async def test_chat_ends(ending: str) -> None:
    tail = "never asked\n" if ending else ""
    api = FakeApi(reply(text("Five"), tokens=(10, 2)))

    output = await run_chat(f"price?\n{ending}{tail}", api)

    assert len(api.requests) == 1
    assert output.count("Five") == 1 and "[1 step, " in output and "10 in" in output


async def test_chat_reset_command_clears_the_history() -> None:
    api = FakeApi(reply(text("a")), reply(text("b")))

    await run_chat("one\n/reset\ntwo\n", api)

    assert api.messages(1) == [question("two")]


@pytest.mark.parametrize("command", ["/reset:", "/prompt", "/read", "/"])
async def test_chat_does_not_send_unknown_commands_to_the_model(command: str) -> None:
    api = FakeApi(reply(text("Five")))

    output = await run_chat(f"{command}\nprice?\n", api)

    assert f"unknown command {command!r}, use /help" in output
    assert len(api.requests) == 1 and api.messages(0) == [question("price?")]


async def test_help_lists_the_commands() -> None:
    output = await run_chat("/help\n", FakeApi())

    commands = ("/prompts", "/prompt", "/resources", "/read", "/attach", "/reset", "/exit")
    assert all(f"{command} " in output for command in commands)


async def test_prompts_and_resources_are_listed_without_the_model() -> None:
    api = FakeApi()

    output = await run_chat("/prompts\n/resources\n", api)

    assert "compare: Compare chains" in output and "token: Symbol" in output
    assert "note (optional): Any" in output
    assert "test://card/{id}" in output and "Card: What is known" in output
    assert api.requests == []


async def test_prompt_becomes_an_ordinary_question() -> None:
    api = FakeApi(reply(text("Done")))
    session = FakeSession()

    output = await run_chat('/prompt compare token="W ETH"\n', api, session)

    assert session.prompt_calls == [("compare", {"token": "W ETH"})]
    assert api.messages(0) == [question("Compare W ETH")]
    assert output.index("Compare W ETH") < output.index("Done")


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("/prompt nope a=b", "unknown prompt 'nope', use /prompts"),
        ("/prompt compare", "missing arguments: token"),
        ("/prompt compare WETH", "write arguments as name=value, not 'WETH'"),
        ("/prompt compare tokn=WETH", "unknown argument 'tokn', compare takes token, note"),
        ("/prompt compare token=A token=B", "argument 'token' is given twice"),
        ("/prompt compare token=bad", "error: token must be a symbol"),
        ('/prompt compare token="A', "a quote is not closed"),
        ("/read test://nope", "error: Unknown resource"),
        ("/read test://slow", "error: the server did not respond in time"),
        ("/read test://dead", "error: the server is not available"),
        ("/attach", "nothing to attach, use /read first"),
    ],
)
async def test_command_errors_do_not_reach_the_model(command: str, message: str) -> None:
    api = FakeApi()

    output = await run_chat(f"{command}\n", api)

    assert message in output
    assert api.requests == []


async def test_attached_resource_goes_into_the_next_question_only() -> None:
    api = FakeApi(reply(text("a")), reply(text("b")))

    output = await run_chat("/read test://card/1\n/attach\n/attach\none\ntwo\n", api)

    attached = '<resource uri="test://card/1">\n{"symbol": "WETH"}\n</resource>'
    first = {"role": "user", "content": [text(attached), text("one")]}
    assert '{"symbol": "WETH"}' in output
    assert api.messages(0) == [first]
    assert api.messages(1)[0] == first and api.messages(1)[-1] == question("two")


async def test_a_resource_that_was_only_shown_is_not_sent() -> None:
    api = FakeApi(reply(text("a")))

    await run_chat("/read test://card/1\none\n", api)

    assert api.messages(0) == [question("one")]


async def test_reset_also_drops_attached_resources() -> None:
    api = FakeApi(reply(text("a")))

    await run_chat("/read test://card/1\n/attach\n/reset\none\n", api)

    assert api.messages(0) == [question("one")]


async def test_guard_checks_an_answer_against_the_attached_resource() -> None:
    known, invented = "0x" + "a" * 40, "0x" + "b" * 40
    card = {"address": known, "warnings": [{"address": known, "message": "LINK is a copy."}]}
    api = FakeApi(reply(text(f"{known} and {invented}")))
    agent = make_agent(api)

    answer = await agent.ask("what is it?", [ResourceText("test://card/1", "{}", card)])

    assert "Warning: LINK is a copy." in answer.text
    assert f"the address {invented} came" in answer.text
    assert f"the address {known} came" not in answer.text


async def test_session_reads_prompts_and_resources_of_the_server() -> None:
    server = MCPServer("small")
    server.prompt(name="hello", description="Say hello")(lambda: "Hello!")
    server.resource("test://plain", name="plain")(lambda: "just text")
    server.resource("test://json", name="json", mime_type="application/json")(lambda: '{"a": 1}')

    async with open_session(lambda: server, timeout_seconds=5) as session:
        assert [p.name for p in await session.list_prompts()] == ["hello"]
        assert await session.get_prompt("hello", {}) == "Hello!"
        assert [(r.uri, r.title) for r in await session.list_resources()] == [
            ("test://plain", "plain"),
            ("test://json", "json"),
        ]
        plain = await session.read_resource("test://plain")
        data = await session.read_resource("test://json")

    assert (plain.text, plain.structured) == ("just text", None)
    assert data.structured == {"a": 1}


@pytest.mark.parametrize(
    ("status", "expected"), [(401, "ANTHROPIC_API_KEY"), (400, "credit balance is too low")]
)
async def test_chat_survives_an_api_error(status: int, expected: str) -> None:
    output = await run_chat("one\ntwo\n", FakeApi(Failure(status), reply(text("fine now"))))

    assert expected in output and "fine now" in output
    assert KEY not in output


async def test_chat_survives_a_network_error() -> None:
    class Offline(FakeApi):
        def __call__(self, request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("no network")

    assert "APIConnectionError" in await run_chat("one\n", Offline())


# --- command line ---


@pytest.fixture
def command(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Runs main() without changing the logging of the test run."""
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)

    def run(*arguments: str) -> None:
        monkeypatch.setattr(sys, "argv", ["pool-prices-assistant", *arguments])
        cli.main()

    return run


def test_missing_key_is_reported_by_name(command: Callable[..., None]) -> None:
    with pytest.raises(SystemExit, match="ANTHROPIC_API_KEY"):
        command()


def test_invalid_setting_is_reported_without_values(
    command: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setenv("ASSISTANT_MAX_STEPS", "0")

    with pytest.raises(SystemExit) as caught:
        command()

    assert "ASSISTANT_MAX_STEPS" in str(caught.value) and KEY not in str(caught.value)


@pytest.mark.parametrize("arguments", [(), ("--verbose",)])
def test_server_logs_go_to_stderr_only_when_asked(
    command: Callable[..., None], monkeypatch: pytest.MonkeyPatch, arguments: tuple[str, ...]
) -> None:
    logs: list[Any] = []

    async def fake_run(settings: Any, prices: Any, *, server_log: Any) -> None:
        logs.append(server_log)

    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setattr(cli, "run", fake_run)

    command(*arguments)

    assert (logs[0] is sys.stderr) == bool(arguments)


@pytest.mark.parametrize(
    ("error", "leaves"), [(SessionStartError("no server"), SystemExit), (KeyboardInterrupt(), None)]
)
def test_main_ends_without_a_traceback(
    command: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    leaves: type[BaseException] | None,
) -> None:
    async def fake_run(settings: Any, prices: Any, *, server_log: Any) -> None:
        raise error

    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setattr(cli, "run", fake_run)

    if leaves is None:
        command()
    else:
        with pytest.raises(leaves, match="--verbose"):
            command()


async def test_run_connects_the_parts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    api = FakeApi(reply(text("Looking"), call("t1", "numbers")), reply(text("Two chains")))
    read_end, write_end = os.pipe()
    os.write(write_end, b"chains?\n")
    os.close(write_end)

    class Stdin:
        def fileno(self) -> int:
            return read_end

        def isatty(self) -> bool:
            return False

    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setattr(cli, "api_client", lambda settings: api.client())
    monkeypatch.setattr(cli, "stdio_server", lambda env, log: small_server())
    monkeypatch.setattr(sys, "stdin", Stdin())
    try:
        await cli.run(AssistantSettings(), PRICES, server_log=io.StringIO())
    finally:
        os.close(read_end)

    output = capsys.readouterr().out
    positions = [
        output.index(s) for s in ("Looking", "numbers()", "numbers -> 8453 1", "Two chains")
    ]
    assert positions == sorted(positions)
    assert "Be careful" in api.requests[0]["system"][0]["text"]


def test_entry_point_is_declared() -> None:
    import tomllib

    project = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    scripts = project["project"]["scripts"]

    assert scripts["pool-prices-assistant"] == "pool_prices.assistant.cli:main"
    assert callable(cli.main)
