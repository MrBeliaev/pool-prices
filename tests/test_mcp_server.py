"""MCP server: tools, schemas, errors and lifecycle, through an in-memory MCP client."""

import tomllib
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import Client
from mcp.types import CallToolResult, TextContent, Tool

from pool_prices import mcp_server
from pool_prices.assistant.agent import ROLE
from pool_prices.chain.registry import ChainContext, ChainRegistry
from pool_prices.config import MULTICALL_ADDRESS, Settings
from pool_prices.dex.v2 import quote_from_reserves
from pool_prices.errors import (
    NoRouteError,
    PoolPricesError,
    QuotersFailedError,
    UnsupportedChainError,
    UnsupportedPairError,
)
from pool_prices.models import Route, Token, TokenMatch, TokenSearch, TokenWarning
from pool_prices.runtime import Runtime
from pool_prices.service import PriceResult, RouteResult
from tests.test_service import DAI, RICH, USDC, USDC_ADDR, WETH, WETH_ADDR, make_pool

ROOT = Path(__file__).parent.parent
SECRET = "s3cr3t-api-key"
TOOLS = {"list_chains", "find_tokens", "get_quote", "get_route"}
BIG = 10**30  # far beyond 2**64: must survive JSON as a string


class FakeProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str, int]] = []
        self.error: Exception | None = None
        self.warnings: tuple[TokenWarning, ...] = ()

    async def best_quote(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> PriceResult:
        self.calls.append(("quote", chain_id, token_in, token_out, amount_in))
        if self.error is not None:
            raise self.error
        best = quote_from_reserves(make_pool(1), WETH, USDC, amount_in, RICH)
        other = quote_from_reserves(make_pool(2), WETH, USDC, amount_in, (RICH[0] // 2, RICH[1]))
        return PriceResult(
            best=best, alternatives=(other,), block=19_000_000, warnings=self.warnings
        )

    async def best_route(
        self, chain_id: int, token_in: str, token_out: str, amount_in: int
    ) -> RouteResult:
        self.calls.append(("route", chain_id, token_in, token_out, amount_in))
        if self.error is not None:
            raise self.error
        first = quote_from_reserves(make_pool(2, tokens=(WETH, DAI)), WETH, DAI, amount_in, RICH)
        second = quote_from_reserves(
            make_pool(3, tokens=(DAI, USDC)), DAI, USDC, first.amount_out, RICH
        )
        direct = quote_from_reserves(make_pool(1), WETH, USDC, amount_in, RICH)
        return RouteResult(
            best=Route(hops=(first, second)),
            alternatives=(Route(hops=(direct,)),),
            block=777,
            warnings=self.warnings,
        )


class FakeTokens:
    """The part of DB the tools use directly: token search and lookup by address."""

    def __init__(self) -> None:
        self.searches: list[tuple[int, str, int, bool]] = []
        self.lookups: list[tuple[int, str]] = []
        self.result = TokenSearch(tokens=(), hidden_suspicious=0)
        self.error: Exception | None = None

    async def find_tokens(
        self, chain_id: int, query: str, *, limit: int = 10, include_suspicious: bool = False
    ) -> TokenSearch:
        self.searches.append((chain_id, query, limit, include_suspicious))
        if self.error is not None:
            raise self.error
        return self.result

    async def get_token(self, chain_id: int, address: str) -> Token | None:
        self.lookups.append((chain_id, address))
        if self.error is not None:
            raise self.error
        return {WETH.address: WETH, USDC.address: USDC}.get(address.lower())


def chain_registry(*chain_ids: int) -> ChainRegistry:
    fake_w3: Any = object()
    return ChainRegistry(
        ChainContext(chain_id=i, w3=fake_w3, multicall_address=MULTICALL_ADDRESS, timeout=5.0)
        for i in chain_ids
    )


class Lifecycle:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.settings_seen: list[object] = []


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
def tokens() -> FakeTokens:
    return FakeTokens()


@pytest.fixture
def lifecycle(
    monkeypatch: pytest.MonkeyPatch, provider: FakeProvider, tokens: FakeTokens
) -> Lifecycle:
    """Replaces settings, logging setup and the real DB/RPC runtime with fakes."""
    seen = Lifecycle()
    settings = SimpleNamespace(log_level="INFO", log_json=False)

    @asynccontextmanager
    async def fake_open_runtime(received: object, **_: Any) -> AsyncGenerator[Runtime]:
        seen.settings_seen.append(received)
        seen.events.append("open")
        try:
            yield Runtime(
                provider=provider,  # type: ignore[arg-type]
                chains=chain_registry(8453, 1),
                db=tokens,  # type: ignore[arg-type]
            )
        finally:
            seen.events.append("close")

    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "open_runtime", fake_open_runtime)
    seen.settings_seen.append(settings)  # first item: the object get_settings returns
    return seen


def text_of(result: CallToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def quote_args(**overrides: Any) -> dict[str, Any]:
    return {
        "chain_id": 1,
        "token_in": WETH_ADDR,
        "token_out": USDC_ADDR,
        "amount_in": str(10**18),
        **overrides,
    }


async def tools_by_name(client: Client) -> dict[str, Tool]:
    return {tool.name: tool for tool in (await client.list_tools()).tools}


def resolve(schema: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    """Follow a local $ref (#/$defs/Name) inside a tool's JSON schema."""
    ref = node.get("$ref")
    if ref is None:
        return node
    resolved: dict[str, Any] = schema["$defs"][ref.rsplit("/", 1)[-1]]
    return resolved


# --- server and tool definitions ---


def test_server_is_named_pool_prices() -> None:
    assert mcp_server.mcp.name == "pool-prices"


def test_server_instructions_give_the_order_of_calls_and_the_rules() -> None:
    instructions = mcp_server.mcp.instructions or ""

    order = [instructions.index(f"call {t}") for t in ("list_chains", "find_tokens")]
    order.append(instructions.index("Call get_route"))
    assert order == sorted(order)
    assert "Never invent or recall token addresses" in instructions
    assert "`warnings`" in instructions
    assert "never convert" in instructions


async def test_server_exposes_exactly_the_read_only_tools(lifecycle: Lifecycle) -> None:
    async with Client(mcp_server.mcp) as client:
        tools = await tools_by_name(client)

        assert set(tools) == TOOLS
        for tool in tools.values():
            assert tool.annotations is not None, tool.name
            assert tool.annotations.read_only_hint is True, tool.name
            assert tool.annotations.open_world_hint is True, tool.name


async def test_every_tool_has_a_description_for_the_model(lifecycle: Lifecycle) -> None:
    """The model picks tools by their description; an empty one makes a tool unusable."""
    async with Client(mcp_server.mcp) as client:
        for tool in (await tools_by_name(client)).values():
            assert tool.description, f"{tool.name} has no description (add a docstring)"
            assert len(tool.description) >= 20, tool.name


@pytest.mark.parametrize("name", ["get_quote", "get_route"])
async def test_quote_tools_input_schema(lifecycle: Lifecycle, name: str) -> None:
    async with Client(mcp_server.mcp) as client:
        schema = (await tools_by_name(client))[name].input_schema
        properties = schema["properties"]

        required = {"chain_id", "token_in", "token_out"}
        assert set(properties) == required | {"amount_in", "amount_in_decimals"}
        assert set(schema["required"]) == required
        assert "ctx" not in properties
        assert properties["chain_id"]["type"] == "integer"
        assert properties["chain_id"]["exclusiveMinimum"] == 0
        for field in ("token_in", "token_out"):
            assert properties[field]["pattern"] == "^0x[0-9a-fA-F]{40}$"
        raw = next(x for x in properties["amount_in"]["anyOf"] if x["type"] == "string")
        assert raw["pattern"] == "^[0-9]{1,78}$"
        assert "smallest unit" in properties["amount_in"]["description"]
        assert "whole tokens" in properties["amount_in_decimals"]["description"]


async def test_list_chains_takes_no_arguments(lifecycle: Lifecycle) -> None:
    async with Client(mcp_server.mcp) as client:
        schema = (await tools_by_name(client))["list_chains"].input_schema

        assert schema.get("properties", {}) == {}


async def test_quote_output_schema_declares_amounts_as_strings(lifecycle: Lifecycle) -> None:
    """Amounts are serialized as strings; an `integer` schema makes clients reject them."""
    async with Client(mcp_server.mcp) as client:
        schema = (await tools_by_name(client))["get_quote"].output_schema
        assert schema is not None

        quote = resolve(schema, schema["properties"]["best"])
        for field in ("amount_in", "amount_out", "pool_liquidity_out"):
            assert resolve(schema, quote["properties"][field])["type"] == "string", field


# --- tool calls ---


async def test_list_chains_returns_configured_chains_in_order(lifecycle: Lifecycle) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("list_chains", {})

        assert not result.is_error
        assert result.structured_content == {"result": [8453, 1]}


async def test_get_quote_returns_best_and_alternatives(
    lifecycle: Lifecycle, provider: FakeProvider
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("get_quote", quote_args())

        assert not result.is_error, text_of(result)
        body = result.structured_content
        assert body is not None
        expected = quote_from_reserves(make_pool(1), WETH, USDC, 10**18, RICH)
        assert body["best"]["amount_out"] == str(expected.amount_out)
        assert body["best"]["pool"]["address"] == make_pool(1).address
        assert len(body["alternatives"]) == 1
        assert body["block_number"] == 19_000_000
        assert provider.calls == [("quote", 1, WETH_ADDR, USDC_ADDR, 10**18)]


async def test_get_quote_keeps_large_amounts_exact(lifecycle: Lifecycle) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("get_quote", quote_args(amount_in=str(BIG)))

        assert not result.is_error, text_of(result)
        body = result.structured_content
        assert body is not None
        assert body["best"]["amount_in"] == str(BIG)
        assert isinstance(body["best"]["amount_out"], str)
        assert body["best"]["amount_out"].isdecimal()  # bounded by the pool reserve


async def test_get_quote_also_returns_text_content(lifecycle: Lifecycle) -> None:
    """Clients without structured output support read the JSON text block."""
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("get_quote", quote_args())

        assert '"amount_out"' in text_of(result)


async def test_get_route_returns_hops_and_totals(
    lifecycle: Lifecycle, provider: FakeProvider
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("get_route", quote_args(chain_id=8453))

        assert not result.is_error, text_of(result)
        body = result.structured_content
        assert body is not None
        best = body["best"]
        assert [hop["token_out"]["symbol"] for hop in best["hops"]] == ["DAI", "USDC"]
        assert best["amount_in"] == str(10**18)
        assert best["amount_out"] == best["hops"][-1]["amount_out"]
        assert [len(r["hops"]) for r in body["alternatives"]] == [1]
        assert body["block_number"] == 777
        assert provider.calls == [("route", 8453, WETH_ADDR, USDC_ADDR, 10**18)]


# --- find_tokens ---


async def test_find_tokens_returns_trust_and_the_hidden_count(
    lifecycle: Lifecycle, tokens: FakeTokens
) -> None:
    match = TokenMatch(
        **USDC.model_dump(),
        name="USD Coin",
        listed=True,
        listed_by=("manual",),
        suspicious=False,
    )
    tokens.result = TokenSearch(tokens=(match,), hidden_suspicious=2)
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("find_tokens", {"chain_id": 1, "query": " usdc "})

        assert not result.is_error, text_of(result)
        assert result.structured_content == {
            "tokens": [
                {
                    "chain_id": 1,
                    "address": USDC_ADDR.lower(),
                    "symbol": "USDC",
                    "decimals": 6,
                    "name": "USD Coin",
                    "listed": True,
                    "listed_by": ["manual"],
                    "suspicious": False,
                }
            ],
            "hidden_suspicious": 2,
            "warnings": [],
        }
        assert tokens.searches == [(1, "usdc", 10, False)]


async def test_find_tokens_passes_limit_and_flag(lifecycle: Lifecycle, tokens: FakeTokens) -> None:
    async with Client(mcp_server.mcp) as client:
        args = {"chain_id": 8453, "query": USDC_ADDR, "limit": 50, "include_suspicious": True}
        result = await client.call_tool("find_tokens", args)

        assert not result.is_error, text_of(result)
        assert tokens.searches == [(8453, USDC_ADDR, 50, True)]


@pytest.mark.parametrize(
    ("query", "listed", "suspicious", "codes"),
    [
        (USDC_ADDR, False, False, ["unlisted"]),
        (USDC_ADDR, False, True, ["suspicious"]),
        ("usdc", False, True, ["suspicious"]),
        ("usdc", False, False, []),
        (USDC_ADDR, True, False, []),
    ],
)
async def test_find_tokens_warns_about_fakes_and_about_an_unlisted_address(
    lifecycle: Lifecycle,
    tokens: FakeTokens,
    query: str,
    listed: bool,
    suspicious: bool,
    codes: list[str],
) -> None:
    match = TokenMatch(**USDC.model_dump(), listed=listed, listed_by=(), suspicious=suspicious)
    tokens.result = TokenSearch(tokens=(match,), hidden_suspicious=0)
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("find_tokens", {"chain_id": 1, "query": query})

    assert result.structured_content is not None
    warnings = result.structured_content["warnings"]
    assert [w["code"] for w in warnings] == codes
    assert all(w["address"] == USDC.address for w in warnings)
    assert not any("price" in w["message"] for w in warnings)  # there is none in a search


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("find_tokens", {"query": "x" * 5_000}),
        ("get_route", {"token_in": "x" * 5_000, "token_out": USDC_ADDR, "amount_in": "1"}),
        ("get_route", {"token_in": USDC_ADDR, "token_out": WETH_ADDR, "amount_in": "9" * 5_000}),
        (
            "get_route",
            {"token_in": USDC_ADDR, "token_out": WETH_ADDR, "amount_in_decimals": "x" * 5_000},
        ),
        (
            "get_route",
            {"token_in": USDC_ADDR, "token_out": WETH_ADDR, "amount_in_decimals": "x" * 120},
        ),
    ],
)
async def test_an_error_does_not_repeat_a_long_input(
    lifecycle: Lifecycle, tool: str, arguments: dict[str, Any]
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(tool, {"chain_id": 1, **arguments})

    assert result.is_error
    assert "x" * 60 not in text_of(result) and "9" * 60 not in text_of(result)
    assert len(text_of(result)) < 600


async def test_the_model_sees_no_names_of_settings(lifecycle: Lifecycle) -> None:
    """Instructions and tool descriptions are sent to the model on every question."""
    async with Client(mcp_server.mcp) as client:
        tools = (await client.list_tools()).tools
        shown = " ".join([client.instructions or "", ROLE, *(t.model_dump_json() for t in tools)])

    names = [name.upper() for name in Settings.model_fields if name != "chains"]
    assert not [name for name in [*names, "ANTHROPIC_API_KEY", "rpc_url"] if name in shown]


async def test_find_tokens_without_matches_is_not_an_error(lifecycle: Lifecycle) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("find_tokens", {"chain_id": 1, "query": "nope"})

        assert not result.is_error
        assert result.structured_content == {"tokens": [], "hidden_suspicious": 0, "warnings": []}


async def test_find_tokens_on_unknown_chain_fails_like_a_quote(
    lifecycle: Lifecycle, tokens: FakeTokens
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("find_tokens", {"chain_id": 56, "query": "usdc"})

        assert result.is_error
        assert "chain 56 is not supported (supported: 8453, 1)" in text_of(result)
        assert tokens.searches == []


@pytest.mark.parametrize(
    "override",
    [{"query": ""}, {"query": "   "}, {"query": "a" * 43}, {"limit": 0}, {"limit": 51}],
    ids=["empty", "blank", "too-long", "limit-0", "limit-51"],
)
async def test_find_tokens_rejects_invalid_input_before_the_database(
    lifecycle: Lifecycle, tokens: FakeTokens, override: dict[str, Any]
) -> None:
    async with Client(mcp_server.mcp) as client:
        args = {"chain_id": 1, "query": "usdc", **override}
        result = await client.call_tool("find_tokens", args)

        assert result.is_error
        assert tokens.searches == []


async def test_find_tokens_description_tells_how_to_read_the_result(lifecycle: Lifecycle) -> None:
    async with Client(mcp_server.mcp) as client:
        description = (await tools_by_name(client))["find_tokens"].description or ""

        for phrase in (
            "Always call this",
            "hidden_suspicious",
            "bridged USDC",
            "only if the user explicitly asks",
            "use WETH",
        ):
            assert phrase in description, phrase


async def test_database_errors_do_not_leak_their_message(
    lifecycle: Lifecycle, tokens: FakeTokens
) -> None:
    async with Client(mcp_server.mcp) as client:
        tokens.error = RuntimeError(f"postgres://user:{SECRET}@host failed")
        search = await client.call_tool("find_tokens", {"chain_id": 1, "query": "usdc"})
        quote = await client.call_tool("get_quote", human_args("1"))

        for result in (search, quote):
            assert result.is_error
            assert "internal error" in text_of(result)
            assert SECRET not in text_of(result)


# --- human amounts and warnings ---


def human_args(amount: str, **overrides: Any) -> dict[str, Any]:
    args = quote_args(amount_in_decimals=amount, **overrides)
    del args["amount_in"]
    return args


@pytest.mark.parametrize(("tool", "kind"), [("get_quote", "quote"), ("get_route", "route")])
async def test_human_amount_reaches_the_service_in_smallest_units(
    lifecycle: Lifecycle, provider: FakeProvider, tokens: FakeTokens, tool: str, kind: str
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(tool, human_args("1"))

        assert not result.is_error, text_of(result)
        assert provider.calls == [(kind, 1, WETH_ADDR, USDC_ADDR, 10**18)]
        assert tokens.lookups == [(1, WETH_ADDR)]


async def test_integer_amount_needs_no_token_lookup(
    lifecycle: Lifecycle, tokens: FakeTokens
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("get_quote", quote_args(amount_in_decimals=None))

        assert not result.is_error, text_of(result)
        assert tokens.lookups == []


@pytest.mark.parametrize("tool", ["get_quote", "get_route"])
@pytest.mark.parametrize(
    ("args", "message"),
    [
        (quote_args(amount_in_decimals="1"), "exactly one of amount_in and amount_in_decimals"),
        (quote_args(amount_in=None), "exactly one of amount_in and amount_in_decimals"),
        (human_args("1,5"), "dot, no commas"),
        (human_args("1e3"), "dot, no commas or exponent"),
        (human_args("0"), "must be positive"),
        (human_args("1.0000001", token_in=USDC_ADDR, token_out=WETH_ADDR), "this token has 6"),
        (human_args("1" + "0" * 60), "fit into uint256"),
        (human_args("1", token_in=DAI.address), "call find_tokens first"),
        (human_args("1", chain_id=56), "chain 56 is not supported (supported: 8453, 1)"),
        (quote_args(amount_in="0"), "must be positive"),
        (quote_args(amount_in="9" * 78), "fit into uint256"),
    ],
    ids=[
        "both",
        "none",
        "comma",
        "exponent",
        "zero",
        "too-many-decimals",
        "above-uint256",
        "unknown-token",
        "unknown-chain",
        "raw-zero",
        "raw-above-uint256",
    ],
)
async def test_bad_amounts_explain_themselves_and_never_reach_the_service(
    lifecycle: Lifecycle, provider: FakeProvider, tool: str, args: dict[str, Any], message: str
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(tool, args)

        assert result.is_error
        assert message in text_of(result)
        assert provider.calls == []


@pytest.mark.parametrize("tool", ["get_quote", "get_route"])
async def test_result_has_human_fields_and_warnings(
    lifecycle: Lifecycle, provider: FakeProvider, tool: str
) -> None:
    provider.warnings = (TokenWarning(code="unlisted", address=USDC_ADDR, message="check it"),)
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(tool, human_args("1.5"))

        assert not result.is_error, text_of(result)
        body = result.structured_content
        assert body is not None
        assert body["warnings"] == [
            {"code": "unlisted", "address": USDC_ADDR.lower(), "message": "check it"}
        ]
        assert body["best"]["amount_in_decimals"] == "1.5"
        assert {"amount_out_decimals", "rate"} <= set(body["best"])


# --- errors ---

DOMAIN_ERRORS = [
    NoRouteError("no pools for the pair on chain 1"),
    UnsupportedChainError("chain 56 is not supported (supported: 8453, 1)"),
    UnsupportedPairError("token_in and token_out must be different"),
    QuotersFailedError("chain 1: rpc unavailable, could not fetch block number"),
]


@pytest.mark.parametrize("tool", ["get_quote", "get_route"])
@pytest.mark.parametrize("error", DOMAIN_ERRORS, ids=lambda e: type(e).__name__)
async def test_domain_errors_reach_the_model_as_tool_errors(
    lifecycle: Lifecycle, provider: FakeProvider, tool: str, error: PoolPricesError
) -> None:
    async with Client(mcp_server.mcp) as client:
        provider.error = error

        result = await client.call_tool(tool, quote_args())

        assert result.is_error
        assert str(error) in text_of(result)


@pytest.mark.parametrize("tool", ["get_quote", "get_route"])
async def test_unexpected_errors_do_not_leak_their_message(
    lifecycle: Lifecycle, provider: FakeProvider, tool: str
) -> None:
    """A raw exception can carry an RPC URL with an API key: only domain errors are shown."""
    async with Client(mcp_server.mcp) as client:
        provider.error = RuntimeError(f"POST https://rpc.example/v2/{SECRET} failed")

        result = await client.call_tool(tool, quote_args())

        assert result.is_error
        assert SECRET not in text_of(result)


@pytest.mark.parametrize("tool", ["get_quote", "get_route"])
@pytest.mark.parametrize(
    "override",
    [
        {"token_in": "0x123"},
        {"token_out": "USDC"},
        {"amount_in": "1.5"},
        {"amount_in": "-1"},
        {"amount_in": "1" + "0" * 78},
        {"amount_in": 1000},
        {"chain_id": 0},
        {"chain_id": -1},
    ],
    ids=[
        "short-address",
        "symbol-address",
        "fraction",
        "negative",
        "too-long",
        "number-not-string",
        "zero-chain",
        "negative-chain",
    ],
)
async def test_invalid_input_is_rejected_before_the_service(
    lifecycle: Lifecycle, provider: FakeProvider, tool: str, override: dict[str, Any]
) -> None:
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool(tool, quote_args(**override))

        assert result.is_error
        assert provider.calls == []


async def test_missing_argument_is_rejected(lifecycle: Lifecycle, provider: FakeProvider) -> None:
    async with Client(mcp_server.mcp) as client:
        args = quote_args()
        del args["amount_in"]

        result = await client.call_tool("get_quote", args)

        assert result.is_error
        assert provider.calls == []


# --- lifecycle and entry point ---


async def test_runtime_is_opened_from_settings_and_closed_with_the_session(
    lifecycle: Lifecycle,
) -> None:
    async with Client(mcp_server.mcp) as connected:
        await connected.call_tool("list_chains", {})
        assert lifecycle.events == ["open"]

    assert lifecycle.events == ["open", "close"]
    assert lifecycle.settings_seen[1] is lifecycle.settings_seen[0]


async def test_tool_calls_write_nothing_to_stdout(
    lifecycle: Lifecycle, capsys: pytest.CaptureFixture[str]
) -> None:
    """With the stdio transport stdout carries the protocol: any print corrupts it."""
    async with Client(mcp_server.mcp) as client:
        await client.call_tool("get_quote", quote_args())
        await client.call_tool("get_route", quote_args())

        assert capsys.readouterr().out == ""


def test_main_runs_the_stdio_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(mcp_server.mcp, "run", lambda **kwargs: calls.append(kwargs))

    mcp_server.main()

    assert calls == [{"transport": "stdio"}]


def test_lifespan_logs_to_stderr_not_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging
    import sys

    from pool_prices.observability import configure_logging

    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        configure_logging("INFO", json_format=True)
        streams = [getattr(h, "stream", None) for h in root.handlers]
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])

    assert streams == [sys.stderr]


# --- packaging ---


@pytest.fixture
def pyproject() -> Iterator[dict[str, Any]]:
    yield tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_console_script_points_at_main(pyproject: dict[str, Any]) -> None:
    assert pyproject["project"]["scripts"]["pool-prices-mcp"] == "pool_prices.mcp_server:main"


def test_runtime_dependency_is_mcp_without_the_cli_extra(pyproject: dict[str, Any]) -> None:
    runtime = [d for d in pyproject["project"]["dependencies"] if d.startswith("mcp")]
    dev = [d for d in pyproject["dependency-groups"]["dev"] if d.startswith("mcp")]

    assert runtime and all("[" not in d for d in runtime), runtime
    assert any("[cli]" in d for d in dev), dev


@pytest.mark.parametrize("tool", ["get_quote", "get_route"])
async def test_unexpected_errors_are_logged_without_their_message(
    lifecycle: Lifecycle,
    provider: FakeProvider,
    tool: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The MCP library logs unhandled tool exceptions with their text: that text can hold a key."""
    import logging

    provider.error = RuntimeError(f"POST https://rpc.example/v2/{SECRET} failed")

    with caplog.at_level(logging.DEBUG):
        async with Client(mcp_server.mcp) as client:
            result = await client.call_tool(tool, quote_args())

    assert result.is_error
    assert SECRET not in caplog.text
    # the tool itself turns the failure into a ToolError, logged by type only ...
    ours = [r.getMessage() for r in caplog.records if r.name == "pool_prices.mcp_server"]
    assert any("RuntimeError" in m for m in ours), ours
    # ... so the MCP library never sees an unhandled exception (no NameError/UnboundLocalError)
    assert "raised an unexpected exception" not in caplog.text


def test_server_file_loads_the_way_mcp_dev_imports_it() -> None:
    """`mcp dev` runs the file under a name missing from sys.modules.

    A parametrized pydantic generic (such as `Context[Runtime, Any]`) evaluated at import time
    then fails with KeyError, so tool parameters use the `ToolContext` alias instead. The check
    runs in a fresh interpreter: in this one pydantic may already have the generic cached.
    """
    import subprocess
    import sys

    loader = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('server_module', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "print(module.mcp.name)\n"
    )
    path = ROOT / "src" / "pool_prices" / "mcp_server.py"

    done = subprocess.run(
        [sys.executable, "-c", loader, str(path)], capture_output=True, text=True, timeout=60
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip() == "pool-prices"
