"""What tools, resources and prompts of the MCP server share: access to the running service."""

import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver import Context

from pool_prices.errors import UnsupportedChainError
from pool_prices.runtime import Runtime

# `mcp dev` loads the server by its file path, and a parametrized generic fails there.
if TYPE_CHECKING:
    ToolContext = Context[Runtime, Any]
else:
    ToolContext = Context

CHAIN_ID = re.compile(r"[1-9][0-9]{0,17}")

_serving: list[Runtime] = []


def runtime_of(ctx: ToolContext) -> Runtime:
    return ctx.request_context.lifespan_context


@contextmanager
def serving(runtime: Runtime) -> Generator[None]:
    """Makes the runtime available to static resources: the SDK gives them no context."""
    _serving.append(runtime)
    try:
        yield
    finally:
        _serving.remove(runtime)


def current_runtime() -> Runtime:
    return _serving[-1]


def served_chain(runtime: Runtime, value: str) -> int:
    """The chain id from its text. Resources and prompts get their arguments only as text."""
    if not CHAIN_ID.fullmatch(value):
        raise UnsupportedChainError("chain_id must be a number, such as 1 or 8453")
    return runtime.chains.get(int(value)).chain_id
