import sys
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any, TextIO

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.types import TextContent, Tool


class SessionStartError(Exception):
    """The MCP server did not start or did not complete the handshake."""


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    text: str
    is_error: bool = False
    structured: Any = None


class McpSession:
    """One connection to the MCP server, open for the whole run of the assistant."""

    def __init__(self, client: Client, tools: Sequence[Tool]) -> None:
        self._client = client
        self.tools = tuple(tools)
        self.instructions = client.instructions or ""

    async def call(self, name: str, arguments: Mapping[str, Any]) -> ToolOutcome:
        """Runs a tool. Raises only when the call itself fails (server gone, timeout)."""
        result = await self._client.call_tool(name, dict(arguments))
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        return ToolOutcome(
            text=text or "(empty result)",
            is_error=bool(result.is_error),
            structured=result.structured_content,
        )


def stdio_server(env: Mapping[str, str], errlog: TextIO) -> Any:
    """Transport that runs the project's MCP server as a child process."""
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "pool_prices.mcp_server"], env=dict(env)
    )
    return stdio_client(parameters, errlog=errlog)


@asynccontextmanager
async def open_session(
    server: MCPServer[Any] | Any, *, timeout_seconds: float
) -> AsyncGenerator[McpSession]:
    """Connects to the server and closes it on exit; `timeout_seconds` limits every request."""
    async with AsyncExitStack() as stack:
        try:
            client = await stack.enter_async_context(
                Client(server, read_timeout_seconds=timeout_seconds)
            )
            tools = await _all_tools(client)
        except Exception as error:
            raise SessionStartError("the MCP server did not start") from error
        yield McpSession(client, tools)


async def _all_tools(client: Client) -> list[Tool]:
    page = await client.list_tools()
    tools = list(page.tools)
    while page.next_cursor is not None:
        page = await client.list_tools(cursor=page.next_cursor)
        tools.extend(page.tools)
    return tools
