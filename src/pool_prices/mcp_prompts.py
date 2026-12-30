"""Prompts of the MCP server: scenarios that the user starts by name.

An argument gets into the text only after a strict check, so a prompt never carries free text. The
general rules are in the instructions of the server; a prompt describes only its scenario.
"""

import logging
import re
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS
from pydantic import Field

from pool_prices.errors import UnsupportedChainError
from pool_prices.logsafe import describe_error
from pool_prices.mcp_context import ToolContext, runtime_of, served_chain
from pool_prices.models import ADDRESS_PATTERN
from pool_prices.runtime import Runtime

logger = logging.getLogger(__name__)

SYMBOL = re.compile(r"[A-Za-z0-9.+_$-]{1,20}")
AMOUNT = re.compile(r"[0-9]{1,60}(\.[0-9]{1,36})?")

# The values are checked in the functions: the SDK hides why a typed argument was rejected.
Symbol = Annotated[str, Field(description="Token symbol, for example WETH")]
AmountText = Annotated[str, Field(description="How much to swap, in whole tokens: 1 or 0.25")]
Chain = Annotated[str, Field(description="Chain id: 1 is Ethereum, 8453 is Base")]
AddressText = Annotated[str, Field(description="Token address, 0x and 40 hex digits")]


def _invalid(message: str) -> MCPError:
    return MCPError(INVALID_PARAMS, message)


def _symbol(name: str, value: str) -> str:
    if not SYMBOL.fullmatch(value):
        raise _invalid(f"{name} must be a token symbol: up to 20 letters, digits or . + _ $ -")
    return value


def _address(name: str, value: str) -> str:
    if not re.fullmatch(ADDRESS_PATTERN, value):
        raise _invalid(f"{name} must be a token address: 0x and 40 hex digits")
    return value.lower()


def _amount(value: str) -> str:
    if not AMOUNT.fullmatch(value) or not value.strip("0."):
        raise _invalid("amount must be a positive number like 1 or 0.25 (dot, no commas)")
    return value


async def _chain(runtime: Runtime, value: str) -> str:
    """The chain as text for the model: its name and id."""
    try:
        chain_id = served_chain(runtime, value)
    except UnsupportedChainError as error:
        raise _invalid(str(error)) from error
    return await _chain_text(runtime, chain_id)


async def _chain_text(runtime: Runtime, chain_id: int) -> str:
    try:
        name = await runtime.db.get_chain_name(chain_id)
    except Exception as error:
        logger.error("prompt failed: %s", describe_error(error))
        raise MCPError(INTERNAL_ERROR, "internal error, see server logs") from None
    return f"{name} (chain_id {chain_id})"


async def compare_chains(
    token_in: Symbol, token_out: Symbol, amount: AmountText, ctx: ToolContext
) -> str:
    """Compare a swap on all chains"""
    sold, bought = _symbol("token_in", token_in), _symbol("token_out", token_out)
    if sold.lower() == bought.lower():
        raise _invalid("token_in and token_out must be different")
    size = _amount(amount)
    runtime = runtime_of(ctx)
    chains = "\n".join([f"- {await _chain_text(runtime, i)}" for i in runtime.chains.ids()])
    return f"""\
Compare how much {bought} I get for {size} {sold} on each of these chains:
{chains}

1. Find both tokens on every chain.
2. Get the best route on every chain where both tokens are listed.
3. Write the warnings first, if there are any. Then write one line for each chain, best result
   first: the chain, the amount of {bought} and the rate.
4. Do not compare a chain where a token is missing, unlisted or suspicious. Name each such chain
   and say which token is the reason.
"""


async def check_token(chain_id: Chain, address: AddressText, ctx: ToolContext) -> str:
    """Check whether a token is what it claims to be"""
    token = _address("address", address)
    chain = await _chain(runtime_of(ctx), chain_id)
    return f"""\
Check the token {token} on {chain}.

1. Find it by this address.
2. Explain in plain words whether it can be trusted and why: which lists contain it, or that no list
   does.
3. If it is not listed, search for its symbol on the same chain. If a listed token has that symbol,
   give the full address of the listed one and say that the two are different tokens.
4. I did not ask for a price: do not request it and do not mention it.
"""


async def best_route(
    chain_id: Chain,
    token_in: AddressText,
    token_out: AddressText,
    amount: AmountText,
    ctx: ToolContext,
) -> str:
    """Show the best route of a swap in detail"""
    sold, bought = _address("token_in", token_in), _address("token_out", token_out)
    if sold == bought:
        raise _invalid("token_in and token_out must be different")
    size = _amount(amount)
    chain = await _chain(runtime_of(ctx), chain_id)
    return f"""\
Find the best route on {chain} for {size} of the token {sold} to the token {bought}.

Show the amount I get and the rate, the path token by token, the intermediate token (or say that the
route is direct), the fee of every pool, and the block number of the quote.
"""


def register_prompts(server: MCPServer[Runtime]) -> None:
    server.prompt(title="Compare chains")(compare_chains)
    server.prompt(title="Check a token")(check_token)
    server.prompt(title="Best route")(best_route)
