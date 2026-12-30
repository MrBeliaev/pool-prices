import argparse
import asyncio
import json
import os
import signal
import sys
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Protocol, TextIO

import anthropic
from prompt_toolkit import PromptSession
from pydantic import ValidationError

from pool_prices.assistant.agent import Agent, Answer, Ending, Limits
from pool_prices.assistant.commands import COMMAND_PREFIX, Commands
from pool_prices.assistant.pricing import ModelPrices, Spending, UnknownModelError, prices_of
from pool_prices.assistant.session import (
    ResourceText,
    SessionStartError,
    ToolOutcome,
    open_session,
    stdio_server,
)
from pool_prices.assistant.settings import AssistantSettings, server_environment
from pool_prices.observability import configure_logging

EXIT_COMMANDS = {"", "/exit", "/quit"}
RESET_COMMAND = "/reset"
GREETING = (
    "Ask about DEX prices. Ctrl+C interrupts an answer; /reset clears the history; "
    "/help shows all commands; /exit, an empty line or Ctrl+D quits."
)
NOTES = {
    Ending.TOKEN_LIMIT: "The answer is cut off: the token limit was reached.",
    Ending.STEP_LIMIT: "I could not finish within the step limit. Try a simpler question.",
    Ending.STOPPED: "The model stopped without finishing the answer",
    Ending.TIME_LIMIT: "I could not finish within the time limit. Try again or ask less at once.",
    Ending.COST_LIMIT: "I stopped: the question reached its cost limit.",
    Ending.LOOP: "I stopped: the model kept repeating the same tool call.",
}


class Reader(Protocol):
    async def read(self) -> str | None: ...


class TerminalReader:
    """Reads lines from a terminal: arrows edit the line, up and down go through the history."""

    def __init__(self) -> None:
        self._session: PromptSession[str] = PromptSession()

    async def read(self) -> str | None:
        """The next line, or None after Ctrl+D or Ctrl+C."""
        try:
            line = await self._session.prompt_async()
        except (EOFError, KeyboardInterrupt):
            return None
        return line.strip()


class LineReader:
    """Reads lines from a pipe or a file without a thread.

    input() in a thread cannot be cancelled, so Ctrl+C would hang until the next Enter.
    """

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buffer = b""
        self._eof = False

    async def read(self) -> str | None:
        """The next line, or None at the end of input (Ctrl+D)."""
        while b"\n" not in self._buffer and not self._eof:
            await self._wait_readable()
            chunk = os.read(self._fd, 4096)
            self._eof = not chunk
            self._buffer += chunk
        if not self._buffer:
            return None
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line.decode(errors="replace").strip()

    async def _wait_readable(self) -> None:
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        try:
            loop.add_reader(self._fd, ready.set)
        except PermissionError:
            return  # a regular file (`< questions.txt`) is always readable
        try:
            await ready.wait()
        finally:
            loop.remove_reader(self._fd)


class Console:
    """The terminal. Also the listener of the agent: prints the answer while it is generated."""

    def __init__(self, out: TextIO) -> None:
        self._out = out
        self._color = out.isatty() and "NO_COLOR" not in os.environ
        self._line_open = False

    def prompt(self) -> None:
        print("\n> ", end="", file=self._out, flush=True)

    def text(self, text: str) -> None:
        self._end_line()
        print(text, file=self._out, flush=True)

    def note(self, text: str) -> None:
        line = f"  {text}"
        self.text(f"\x1b[90m{line}\x1b[0m" if self._color else line)

    def on_text(self, chunk: str) -> None:
        if chunk:
            print(chunk, end="", file=self._out, flush=True)
            self._line_open = not chunk.endswith("\n")

    def on_call(self, name: str, arguments: Mapping[str, Any]) -> None:
        self.note(f"{name}({short_arguments(arguments)})")

    def on_result(self, name: str, outcome: ToolOutcome) -> None:
        self.note(f"{name} -> {summarize(outcome)}")

    def end(self, answer: Answer, session: Spending) -> None:
        """The last lines of an answer. Its text is already on the screen."""
        if answer.ending is Ending.STOPPED:
            self.text(f"{NOTES[answer.ending]} (stop reason: {answer.stop_reason}).")
        elif answer.ending in NOTES:
            self.text(NOTES[answer.ending])
        usage = answer.spent.usage
        self.note(
            f"[{count(answer.steps, 'step')}, {answer.seconds:.1f} s | "
            f"tokens: {usage.input} in, {usage.cache_write} cache write, "
            f"{usage.cache_read} cache read, {usage.output} out | "
            f"{dollars(answer.spent)}, session {dollars(session)}]"
        )

    def failed(self, text: str, session: Spending) -> None:
        self.text(text)
        self.note(f"[session {dollars(session)}]")

    def _end_line(self) -> None:
        if self._line_open:
            print(file=self._out)
            self._line_open = False


def dollars(spent: Spending) -> str:
    return f"${spent.cost:.4f}"


def count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def clip(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else f"{line[: limit - 3]}..."


def short_arguments(arguments: Mapping[str, Any]) -> str:
    return ", ".join(f"{name}={short_value(value)}" for name, value in arguments.items())


def short_value(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if text.startswith("0x") and len(text) > 12:
        return f"{text[:6]}...{text[-4:]}"
    return clip(text, 40)


def summarize(outcome: ToolOutcome) -> str:
    """One line about a tool result. An unknown shape falls back to the start of its text."""
    if outcome.is_error:
        return f"error: {clip(outcome.text, 120)}"
    match outcome.structured:
        case {"tokens": list(tokens), "hidden_suspicious": int(hidden)}:
            return f"{count(len(tokens), 'token')}, {hidden} hidden"
        case {
            "best": {
                "amount_in_decimals": amount_in,
                "amount_out_decimals": amount_out,
                "token_in": {"symbol": symbol_in},
                "token_out": {"symbol": symbol_out},
            },
            "warnings": list(warnings),
        }:
            price = f"{amount_in} {symbol_in} = {amount_out} {symbol_out}"
            return f"{price}, {count(len(warnings), 'warning')}" if warnings else price
    return clip(outcome.text, 80)


@contextmanager
def interrupts(task: asyncio.Task[Any]) -> Generator[None]:
    """Ctrl+C cancels only this task, not the whole program."""
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(task.cancel))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


async def answer(
    agent: Agent, question: str, console: Console, attached: Sequence[ResourceText] = ()
) -> None:
    task = asyncio.create_task(agent.ask(question, attached))
    try:
        with interrupts(task):
            console.end(await task, agent.spent)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        console.failed("[interrupted]", agent.spent)
    except anthropic.AuthenticationError:
        console.failed("The API rejected the key: check ANTHROPIC_API_KEY.", agent.spent)
    except anthropic.APIStatusError as error:
        reason = error.type or error.status_code
        console.failed(f"API error ({reason}): {clip(error.message, 300)}", agent.spent)
    except anthropic.APIError as error:
        console.failed(f"API error: {type(error).__name__}", agent.spent)


async def chat(agent: Agent, commands: Commands, reader: Reader, console: Console) -> None:
    console.text(GREETING)
    while True:
        console.prompt()
        line = await reader.read()
        if line is None or line in EXIT_COMMANDS:
            return
        if line == RESET_COMMAND:
            agent.reset()
            commands.reset()
            console.note("history cleared")
            continue
        question = await commands.run(line) if line.startswith(COMMAND_PREFIX) else line
        if question is not None:
            await answer(agent, question, console, commands.take_attached())


def api_client(settings: AssistantSettings) -> anthropic.AsyncAnthropic:
    """The SDK retries 408, 409, 429, 5xx and network errors and respects `retry-after`.

    In a stream the timeout limits the pause between two events, not the whole response.
    """
    return anthropic.AsyncAnthropic(
        api_key=settings.anthropic_api_key.get_secret_value(),
        max_retries=settings.api_max_retries,
        timeout=anthropic.Timeout(settings.api_timeout_seconds, connect=5.0),
    )


def limits(settings: AssistantSettings) -> Limits:
    return Limits(
        tokens=settings.max_tokens,
        steps=settings.max_steps,
        seconds=settings.max_question_seconds,
        usd=settings.max_question_usd,
        tool_result_chars=settings.max_tool_result_chars,
        compact_keep_questions=settings.compact_keep_questions,
        compact_min_chars=settings.compact_min_chars,
    )


async def run(settings: AssistantSettings, prices: ModelPrices, *, server_log: TextIO) -> None:
    console = Console(sys.stdout)
    async with (
        api_client(settings) as client,
        open_session(
            lambda: stdio_server(server_environment(), server_log),
            timeout_seconds=settings.tool_timeout_seconds,
        ) as session,
    ):
        agent = Agent(
            client,
            session,
            console,
            model=settings.model,
            prices=prices,
            limits=limits(settings),
            prompt_cache=settings.prompt_cache,
        )
        reader = TerminalReader() if sys.stdin.isatty() else LineReader(sys.stdin.fileno())
        await chat(agent, Commands(session, console), reader, console)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="pool-prices-assistant", description="Console assistant for DEX prices"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="show the logs of the MCP server on stderr"
    )
    verbose = parser.parse_args().verbose
    configure_logging("INFO" if verbose else "WARNING", json_format=False)
    try:
        settings = AssistantSettings()
        prices = prices_of(settings.model, settings.prices)
    except ValidationError as error:
        fields = [str(item["loc"][0]) for item in error.errors()]
        names = [name if name.isupper() else f"ASSISTANT_{name.upper()}" for name in fields]
        sys.exit(f"Missing or invalid settings: {', '.join(names)}")
    except UnknownModelError as error:
        sys.exit(f"Error: {error}.")
    try:
        if verbose:
            asyncio.run(run(settings, prices, server_log=sys.stderr))
        else:
            with open(os.devnull, "w") as devnull:
                asyncio.run(run(settings, prices, server_log=devnull))
    except SessionStartError as error:
        sys.exit(f"Error: {error}. Run with --verbose to see its logs.")
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
