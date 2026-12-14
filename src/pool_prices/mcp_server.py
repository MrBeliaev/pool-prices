import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from pool_prices.api import QuoteResponse, RoutesResponse, route_response
from pool_prices.config import get_settings
from pool_prices.errors import PoolPricesError
from pool_prices.logsafe import describe_error
from pool_prices.models import ADDRESS_PATTERN
from pool_prices.observability import configure_logging
from pool_prices.runtime import Runtime, open_runtime

logger = logging.getLogger(__name__)

ChainId = Annotated[int, Field(gt=0, description="EVM chain id; see list_chains")]
Address = Annotated[str, Field(pattern=ADDRESS_PATTERN, description="Token address, 0x...")]
Amount = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{1,78}$",
        description="Integer amount in the token's smallest unit, as a string "
        '(e.g. "1000000000000000000" is 1 WETH)',
    ),
]
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

if TYPE_CHECKING:
    ToolContext = Context[Runtime, Any]
else:
    ToolContext = Context


@asynccontextmanager
async def lifespan(_server: MCPServer[Runtime]) -> AsyncGenerator[Runtime]:
    settings = get_settings()
    configure_logging(settings.log_level, json_format=settings.log_json)
    async with open_runtime(settings) as runtime:
        yield runtime


mcp = MCPServer(
    "pool-prices",
    instructions=(
        "Quotes and routes for token swaps on Uniswap V2/V3/V4 pools. Call list_chains "
        "first. Amounts are integer strings in the token's smallest unit."
    ),
    lifespan=lifespan,
)


def _runtime(ctx: ToolContext) -> Runtime:
    return ctx.request_context.lifespan_context


@mcp.tool(annotations=READ_ONLY)
async def list_chains(ctx: ToolContext) -> list[int]:
    """Chain ids this server can quote on, in configuration order."""
    return list(_runtime(ctx).chains.ids())


@mcp.tool(annotations=READ_ONLY)
async def get_quote(
    chain_id: ChainId,
    token_in: Address,
    token_out: Address,
    amount_in: Amount,
    ctx: ToolContext,
) -> QuoteResponse:
    """Best single-pool swap quote and the alternatives, ranked by amount_out."""
    try:
        result = await _runtime(ctx).provider.best_quote(
            chain_id, token_in, token_out, int(amount_in)
        )
    except PoolPricesError as error:
        raise ToolError(str(error)) from error
    except Exception as error:
        logger.error("tool failed: %s", describe_error(error))
        raise ToolError("internal error, see server logs") from None
    return QuoteResponse(
        best=result.best, alternatives=list(result.alternatives), block_number=result.block
    )


@mcp.tool(annotations=READ_ONLY)
async def get_route(
    chain_id: ChainId,
    token_in: Address,
    token_out: Address,
    amount_in: Amount,
    ctx: ToolContext,
) -> RoutesResponse:
    """Best route, direct or through one intermediate token, and the alternatives."""
    try:
        result = await _runtime(ctx).provider.best_route(
            chain_id, token_in, token_out, int(amount_in)
        )
    except PoolPricesError as error:
        raise ToolError(str(error)) from error
    except Exception as error:
        logger.error("tool failed: %s", describe_error(error))
        raise ToolError("internal error, see server logs") from None
    return RoutesResponse(
        best=route_response(result.best),
        alternatives=[route_response(r) for r in result.alternatives],
        block_number=result.block,
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
