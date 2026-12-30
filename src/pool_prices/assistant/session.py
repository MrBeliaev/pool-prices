import asyncio
import json
import logging
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CONNECTION_CLOSED,
    REQUEST_TIMEOUT,
    PaginatedResult,
    Prompt,
    TextContent,
    TextResourceContents,
    Tool,
)

logger = logging.getLogger(__name__)

Connect = Callable[[], MCPServer[Any] | Any]


class SessionStartError(Exception):
    """The MCP server did not start or did not complete the handshake."""


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    text: str
    is_error: bool = False
    structured: Any = None


@dataclass(frozen=True, slots=True)
class ResourceInfo:
    uri: str
    title: str
    description: str


@dataclass(frozen=True, slots=True)
class ResourceText:
    uri: str
    text: str
    structured: Any = None


class _Connection:
    """One run of the MCP server.

    The client has to be closed by the task that opened it, and a restart happens inside a tool
    call, in a different task. So every connection lives in a task of its own.
    """

    def __init__(self, connect: Connect, timeout_seconds: float) -> None:
        self._connect = connect
        self._timeout_seconds = timeout_seconds
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._live())
        self.client: Client
        self.tools: tuple[Tool, ...] = ()

    async def opened(self) -> None:
        ready = asyncio.create_task(self._ready.wait())
        try:
            await asyncio.wait({ready, self._task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
        if not self._ready.is_set():
            error = self._task.exception()
            raise SessionStartError("the MCP server did not start") from error

    async def close(self) -> None:
        if self._ready.is_set():
            self._stop.set()
        else:
            self._task.cancel()
        await asyncio.wait({self._task})
        if not self._task.cancelled() and (error := self._task.exception()):
            logger.debug("MCP connection ended with %s", type(error).__name__)

    async def _live(self) -> None:
        async with Client(self._connect(), read_timeout_seconds=self._timeout_seconds) as client:
            self.tools = tuple(await _all_tools(client))
            self.client = client
            self._ready.set()
            await self._stop.wait()


class McpSession:
    """The MCP server for the whole run of the assistant.

    A dead server is restarted once per request. Repeating a request is safe: all of them only read.
    """

    def __init__(self, connect: Connect, timeout_seconds: float) -> None:
        self._connect = connect
        self._timeout_seconds = timeout_seconds
        self._connection: _Connection | None = None
        self._restarting = asyncio.Lock()
        self.tools: Sequence[Tool] = ()
        self.instructions = ""

    async def open(self) -> None:
        connection = await self._start()
        self.tools = connection.tools
        self.instructions = connection.client.instructions or ""

    async def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            await connection.close()

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        """Runs a tool. Raises only when the call itself fails, see `_request`."""
        result = await self._request(lambda client: client.call_tool(name, dict(arguments)))
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        return ToolOutcome(
            text=text or "(empty result)",
            is_error=bool(result.is_error),
            structured=result.structured_content,
        )

    async def list_prompts(self) -> list[Prompt]:
        return await self._request(_all_prompts)

    async def get_prompt(self, name: str, arguments: Mapping[str, str]) -> str:
        """The text that the server builds. Raises MCPError if it rejects the arguments."""
        result = await self._request(lambda client: client.get_prompt(name, dict(arguments)))
        contents = [message.content for message in result.messages]
        return "\n\n".join(block.text for block in contents if isinstance(block, TextContent))

    async def list_resources(self) -> list[ResourceInfo]:
        """Resources and templates. The address of a template has {parameters}."""
        return await self._request(_all_resources)

    async def read_resource(self, uri: str) -> ResourceText:
        """Raises MCPError if there is no such resource."""
        result = await self._request(lambda client: client.read_resource(uri))
        parts = [part for part in result.contents if isinstance(part, TextResourceContents)]
        text = "\n".join(part.text for part in parts)
        is_json = len(parts) == 1 and parts[0].mime_type == "application/json"
        return ResourceText(uri=uri, text=text, structured=json.loads(text) if is_json else None)

    async def _request[T](self, send: Callable[[Client], Awaitable[T]]) -> T:
        """Sends a request, and once more to a new server if the old one is gone.

        Raises TimeoutError when the answer is too slow, MCPError when the server rejects the
        request, another error when the server is gone and the restart did not help.
        """
        used = self._connection
        try:
            return await self._send(used, send)
        except Exception as error:
            if not _is_gone(error):
                raise
            logger.warning("the MCP server is gone, restarting it")
            return await self._send(await self._restart(used), send)

    async def _send[T](
        self, connection: _Connection | None, send: Callable[[Client], Awaitable[T]]
    ) -> T:
        if connection is None:
            raise ConnectionError("no MCP server")
        try:
            return await send(connection.client)
        except MCPError as error:
            if error.code == REQUEST_TIMEOUT:
                raise TimeoutError(f"no answer in {self._timeout_seconds} s") from error
            raise

    async def _start(self) -> _Connection:
        connection = _Connection(self._connect, self._timeout_seconds)
        self._connection = connection
        try:
            await connection.opened()
        except BaseException:
            await self.close()
            raise
        return connection

    async def _restart(self, dead: _Connection | None) -> _Connection:
        """Parallel calls notice the same dead server, but only the first one replaces it."""
        async with self._restarting:
            if self._connection is not None and self._connection is not dead:
                return self._connection
            await self.close()
            return await self._start()


def _is_gone(error: Exception) -> bool:
    if isinstance(error, MCPError):
        return bool(error.code == CONNECTION_CLOSED)
    return not isinstance(error, TimeoutError)


def stdio_server(env: Mapping[str, str], errlog: TextIO, cwd: Path | None = None) -> Any:
    """Transport that runs the project's MCP server as a child process."""
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "pool_prices.mcp_server"], env=dict(env), cwd=cwd
    )
    return stdio_client(parameters, errlog=errlog)


@asynccontextmanager
async def open_session(connect: Connect, *, timeout_seconds: float) -> AsyncGenerator[McpSession]:
    """Starts the server and stops it on exit.

    `connect` makes a new transport for every start; `timeout_seconds` limits every request.
    """
    session = McpSession(connect, timeout_seconds)
    await session.open()
    try:
        yield session
    finally:
        await session.close()


async def _pages[P: PaginatedResult](fetch: Callable[..., Awaitable[P]]) -> list[P]:
    pages = [await fetch()]
    while (cursor := pages[-1].next_cursor) is not None:
        pages.append(await fetch(cursor=cursor))
    return pages


async def _all_tools(client: Client) -> list[Tool]:
    return [tool for page in await _pages(client.list_tools) for tool in page.tools]


async def _all_prompts(client: Client) -> list[Prompt]:
    return [prompt for page in await _pages(client.list_prompts) for prompt in page.prompts]


async def _all_resources(client: Client) -> list[ResourceInfo]:
    resources = [r for page in await _pages(client.list_resources) for r in page.resources]
    pages = await _pages(client.list_resource_templates)
    templates = [t for page in pages for t in page.resource_templates]
    return [
        *(ResourceInfo(str(r.uri), r.title or r.name, r.description or "") for r in resources),
        *(ResourceInfo(t.uri_template, t.title or t.name, t.description or "") for t in templates),
    ]
