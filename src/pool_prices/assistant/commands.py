"""Commands of the chat that use the prompts and resources of the MCP server."""

import logging
import shlex
from collections.abc import Mapping, Sequence
from typing import Protocol

from mcp.shared.exceptions import MCPError
from mcp.types import Prompt

from pool_prices.assistant.session import ResourceInfo, ResourceText

logger = logging.getLogger(__name__)

COMMAND_PREFIX = "/"
HELP = """\
/prompts                         prompts of the server with their arguments
/prompt <name> <argument=value>  build a prompt and send it as a question
/resources                       resources of the server with their addresses
/read <address>                  show a resource
/attach                          add the last shown resource to the next question
/reset                           clear the history and the attached resources
/exit                            quit"""


class Server(Protocol):
    async def list_prompts(self) -> list[Prompt]: ...

    async def get_prompt(self, name: str, arguments: Mapping[str, str]) -> str: ...

    async def list_resources(self) -> list[ResourceInfo]: ...

    async def read_resource(self, uri: str) -> ResourceText: ...


class Output(Protocol):
    def text(self, text: str) -> None: ...

    def note(self, text: str) -> None: ...


class CommandError(Exception):
    """The command cannot be run; the text is for the user."""


class Commands:
    def __init__(self, server: Server, output: Output) -> None:
        self._server = server
        self._output = output
        self._shown: ResourceText | None = None
        self._attached: list[ResourceText] = []

    def reset(self) -> None:
        self._attached.clear()

    def take_attached(self) -> tuple[ResourceText, ...]:
        """The resources for the next question. Every one is used once."""
        attached = tuple(self._attached)
        self._attached.clear()
        return attached

    async def run(self, line: str) -> str | None:
        """Runs a command. Returns a question for the model if the command makes one."""
        try:
            return await self._run(line)
        except CommandError as error:
            self._output.note(str(error))
        except MCPError as error:
            self._output.note(f"error: {error.message}")
        except TimeoutError:
            self._output.note("error: the server did not respond in time")
        except Exception as error:
            logger.warning("command failed: %s", type(error).__name__)
            self._output.note("error: the server is not available")
        return None

    async def _run(self, line: str) -> str | None:
        try:
            command, *words = shlex.split(line)
        except ValueError as error:
            raise CommandError("a quote is not closed") from error
        match command, words:
            case "/help", []:
                self._output.text(HELP)
            case "/prompts", []:
                self._show_prompts(await self._server.list_prompts())
            case "/prompt", [name, *pairs]:
                return await self._build_prompt(name, pairs)
            case "/resources", []:
                self._show_resources(await self._server.list_resources())
            case "/read", [uri]:
                self._shown = await self._server.read_resource(uri)
                self._output.text(self._shown.text)
                self._output.note("/attach adds it to the next question")
            case "/attach", []:
                self._attach()
            case _:
                raise CommandError(f"unknown command {line!r}, use /help")
        return None

    def _show_prompts(self, prompts: Sequence[Prompt]) -> None:
        for prompt in prompts:
            self._output.text(f"{prompt.name}: {prompt.description}")
            for argument in prompt.arguments or ():
                optional = "" if argument.required else " (optional)"
                self._output.note(f"{argument.name}{optional}: {argument.description}")

    def _show_resources(self, resources: Sequence[ResourceInfo]) -> None:
        for resource in resources:
            self._output.text(resource.uri)
            self._output.note(f"{resource.title}: {' '.join(resource.description.split())}")

    def _attach(self) -> None:
        if self._shown is None:
            raise CommandError("nothing to attach, use /read first")
        if self._shown not in self._attached:
            self._attached.append(self._shown)
        self._output.note(f"attached to the next question: {self._shown.uri}")

    async def _build_prompt(self, name: str, pairs: Sequence[str]) -> str:
        """The argument names are checked here: the server does not say which one is wrong."""
        prompts = {prompt.name: prompt for prompt in await self._server.list_prompts()}
        if name not in prompts:
            raise CommandError(f"unknown prompt {name!r}, use /prompts")
        known = {argument.name: argument.required for argument in prompts[name].arguments or ()}
        arguments: dict[str, str] = {}
        for pair in pairs:
            key, separator, value = pair.partition("=")
            if not separator:
                raise CommandError(f"write arguments as name=value, not {pair!r}")
            if key not in known:
                raise CommandError(f"unknown argument {key!r}, {name} takes {', '.join(known)}")
            if key in arguments:
                raise CommandError(f"argument {key!r} is given twice")
            arguments[key] = value
        if missing := [key for key, required in known.items() if required and key not in arguments]:
            raise CommandError(f"missing arguments: {', '.join(missing)}")
        question = await self._server.get_prompt(name, arguments)
        self._output.text(question)
        return question
