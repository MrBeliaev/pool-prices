import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping
from typing import Any, TextIO

import anthropic
from pydantic import ValidationError

from pool_prices.assistant.agent import Agent, Answer, Ending
from pool_prices.assistant.session import (
    SessionStartError,
    ToolOutcome,
    open_session,
    stdio_server,
)
from pool_prices.assistant.settings import AssistantSettings, server_environment
from pool_prices.observability import configure_logging

EXIT_COMMANDS = {"", "/exit", "/quit"}
RESET_COMMAND = "/reset"
GREETING = "Ask about DEX prices. /reset clears the history; /exit, an empty line or Ctrl+D quits."
NOTES = {
    Ending.TOKEN_LIMIT: "The answer is cut off: the token limit was reached.",
    Ending.STEP_LIMIT: "I could not finish within the step limit. Try a simpler question.",
    Ending.STOPPED: "The model stopped without finishing the answer",
}


class LineReader:
    """Reads lines from a file descriptor without a thread.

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
    def __init__(self, out: TextIO) -> None:
        self._out = out
        self._color = out.isatty() and "NO_COLOR" not in os.environ

    def prompt(self) -> None:
        print("\n> ", end="", file=self._out, flush=True)

    def text(self, text: str) -> None:
        print(text, file=self._out, flush=True)

    def note(self, text: str) -> None:
        line = f"  {text}"
        self.text(f"\x1b[90m{line}\x1b[0m" if self._color else line)

    def tool(self, name: str, arguments: Mapping[str, Any], outcome: ToolOutcome) -> None:
        self.note(f"{name}({short_arguments(arguments)}) -> {summarize(outcome)}")

    def answer(self, answer: Answer) -> None:
        if answer.text:
            self.text(answer.text)
        if answer.ending is Ending.STOPPED:
            self.text(f"{NOTES[answer.ending]} (stop reason: {answer.stop_reason}).")
        elif answer.ending in NOTES:
            self.text(NOTES[answer.ending])
        self.note(
            f"[{count(answer.steps, 'step')}, "
            f"{answer.input_tokens} tokens in, {answer.output_tokens} out]"
        )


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


async def chat(agent: Agent, reader: LineReader, console: Console) -> None:
    console.text(GREETING)
    while True:
        console.prompt()
        line = await reader.read()
        if line is None or line in EXIT_COMMANDS:
            return
        if line == RESET_COMMAND:
            agent.reset()
            console.note("history cleared")
            continue
        try:
            console.answer(await agent.ask(line))
        except anthropic.AuthenticationError:
            console.text("The API rejected the key: check ANTHROPIC_API_KEY.")
        except anthropic.APIStatusError as error:
            console.text(f"API error {error.status_code}: {clip(error.message, 300)}")
        except anthropic.APIError as error:
            console.text(f"API error: {type(error).__name__}")


async def run(settings: AssistantSettings, *, server_log: TextIO) -> None:
    console = Console(sys.stdout)
    server = stdio_server(server_environment(), server_log)
    async with (
        anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value()) as client,
        open_session(server, timeout_seconds=settings.tool_timeout_seconds) as session,
    ):
        agent = Agent(
            client,
            session,
            model=settings.model,
            max_tokens=settings.max_tokens,
            max_steps=settings.max_steps,
            max_tool_result_chars=settings.max_tool_result_chars,
            on_tool=console.tool,
            on_text=console.text,
        )
        await chat(agent, LineReader(sys.stdin.fileno()), console)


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
    except ValidationError as error:
        fields = [str(item["loc"][0]) for item in error.errors()]
        names = [name if name.isupper() else f"ASSISTANT_{name.upper()}" for name in fields]
        sys.exit(f"Missing or invalid settings: {', '.join(names)}")
    try:
        if verbose:
            asyncio.run(run(settings, server_log=sys.stderr))
        else:
            with open(os.devnull, "w") as devnull:
                asyncio.run(run(settings, server_log=devnull))
    except SessionStartError as error:
        sys.exit(f"Error: {error}. Run with --verbose to see its logs.")
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
