import asyncio
import logging
import sys
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, REQUEST_TIMEOUT, CallToolResult, TextContent, Tool

logger = logging.getLogger(__name__)

Connect = Callable[[], MCPServer[Any] | Any]


class SessionStartError(Exception):
    """The MCP server did not start or did not complete the handshake."""


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    text: str
    is_error: bool = False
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
    """Tools of the MCP server for the whole run of the assistant.

    A dead server is restarted once per call. Repeating a call is safe: all tools only read.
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
        """Runs a tool.

        Raises only when the call itself fails: TimeoutError when the tool is too slow, another
        error when the server is gone and the restart did not help.
        """
        used = self._connection
        try:
            result = await self._call(used, name, arguments)
        except Exception as error:
            if not _is_gone(error):
                raise
            logger.warning("the MCP server is gone, restarting it")
            result = await self._call(await self._restart(used), name, arguments)
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        return ToolOutcome(
            text=text or "(empty result)",
            is_error=bool(result.is_error),
            structured=result.structured_content,
        )

    async def _call(
        self, connection: _Connection | None, name: str, arguments: Mapping[str, Any]
    ) -> CallToolResult:
        if connection is None:
            raise ConnectionError("no MCP server")
        try:
            return await connection.client.call_tool(name, dict(arguments))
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


async def _all_tools(client: Client) -> list[Tool]:
    page = await client.list_tools()
    tools = list(page.tools)
    while page.next_cursor is not None:
        page = await client.list_tools(cursor=page.next_cursor)
        tools.extend(page.tools)
    return tools
