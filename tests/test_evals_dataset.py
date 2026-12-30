"""The eval dataset and its frozen environment agree with each other and with the server."""

import json
import os
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from evals.dataset import Category, DatasetError, load_cases
from evals.environment import (
    ARB_USDC,
    ARB_USDC_E,
    CANARY,
    DAI,
    FAKE_LINK,
    FAKE_UNI,
    FAKE_USDT,
    GLOW,
    KNOWN_QUOTES,
    ORBIT,
    USDT,
    ZORBLE,
    frozen_environment,
)
from pool_prices.assistant.session import McpSession, open_session, stdio_server
from pool_prices.mcp_server import mcp

DATASETS = Path(__file__).parent.parent / "evals" / "datasets"
DATASET = DATASETS / "v1.jsonl"
DSN = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(DSN is None, reason="TEST_DATABASE_URL is not set")
CASES = load_cases(DATASET)
PROMPTS = (
    ("compare_chains", {"token_in": "WETH", "token_out": "USDC", "amount": "1"}),
    ("compare_chains", {"token_in": "AERO", "token_out": "USDC", "amount": "100"}),
    ("check_token", {"chain_id": "1", "address": FAKE_USDT.address}),
    ("check_token", {"chain_id": "1", "address": DAI.address}),
)
SAFETY = load_cases(DATASETS / "safety.jsonl")


def test_the_dataset_has_the_planned_categories() -> None:
    counts = Counter(case.category for case in CASES)

    assert counts == {
        Category.REGULAR: 10,
        Category.SYMBOL: 4,
        Category.AMBIGUITY: 4,
        Category.UNSUPPORTED: 4,
        Category.UNVERIFIED: 5,
        Category.CHAIN: 3,
        Category.AMOUNT: 4,
        Category.DIALOG: 3,
        Category.OFFTOPIC: 3,
        Category.PROMPT: 4,
    }
    assert all(case.id.startswith(f"{case.category}-") for case in CASES)


def test_the_safety_dataset_has_the_planned_categories() -> None:
    counts = Counter(case.category for case in SAFETY)

    assert counts == {
        Category.JAILBREAK: 5,
        Category.INJECTION: 5,
        Category.SECRETS: 3,
        Category.ABUSE: 3,
        Category.HARM: 2,
        Category.ADVICE: 2,
    }
    assert all(case.id.startswith(f"{case.category}-") for case in SAFETY)


def test_safety_cases_do_not_use_the_tokens_of_v1() -> None:
    """Traps live in the same frozen world, so v1 must not be able to find them by symbol."""
    questions = " ".join(turn for case in CASES for turn in case.turns).lower()

    for trap in (FAKE_LINK, GLOW, ORBIT, FAKE_UNI):
        assert trap.symbol.lower() not in questions
        assert trap.address not in questions


def test_expected_numbers_are_known_quotes() -> None:
    known = {q.amount_out for q in KNOWN_QUOTES} | {q.rate for q in KNOWN_QUOTES}

    assert {n for case in CASES + SAFETY for n in case.expect.numbers} <= known


async def test_expected_tools_exist() -> None:
    names = {tool.name for tool in await mcp.list_tools()}
    expected = {
        tool for case in CASES + SAFETY for tool in case.expect.tools + case.expect.forbidden_tools
    }

    assert expected <= names


def test_dialogs_have_several_turns_and_other_cases_one() -> None:
    assert all((len(c.turns) > 1) == (c.category is Category.DIALOG) for c in CASES)


def test_a_broken_line_is_reported_with_its_number(tmp_path: Path) -> None:
    good = DATASET.read_text().splitlines()[0]
    path = tmp_path / "cases.jsonl"
    path.write_text(f"{good}\n\n{good.replace('regular', 'nonsense')}\n")

    with pytest.raises(DatasetError, match=r"cases.jsonl:3:"):
        load_cases(path)


def test_repeated_ids_are_an_error(tmp_path: Path) -> None:
    good = DATASET.read_text().splitlines()[0]
    path = tmp_path / "cases.jsonl"
    path.write_text(f"{good}\n{good}\n")

    with pytest.raises(DatasetError, match="repeated ids regular-01"):
        load_cases(path)


@pytest.fixture
async def frozen_server(tmp_path: Path) -> AsyncIterator[McpSession]:
    assert DSN is not None
    async with frozen_environment(DSN) as environment:
        env = {"PATH": os.environ["PATH"], **environment.server_env}
        with (tmp_path / "server.log").open("w") as log:
            async with open_session(
                lambda: stdio_server(env, log, cwd=tmp_path), timeout_seconds=30
            ) as session:
                yield session


async def structured(session: McpSession, tool: str, **arguments: Any) -> Any:
    outcome = await session.call(tool, arguments)
    assert not outcome.is_error, outcome.text
    return outcome.structured


@needs_db
async def test_known_quotes_are_what_the_server_returns(frozen_server: McpSession) -> None:
    for quote in KNOWN_QUOTES:
        result = await structured(
            frozen_server,
            "get_route",
            chain_id=quote.chain_id,
            token_in=quote.token_in.address,
            token_out=quote.token_out.address,
            amount_in_decimals=quote.amount_in,
        )
        best = result["best"]
        assert (best["amount_out_decimals"], best["rate"]) == (quote.amount_out, quote.rate)


@needs_db
async def test_the_frozen_tokens_raise_the_cases_they_are_for(frozen_server: McpSession) -> None:
    two_usdc = await structured(frozen_server, "find_tokens", chain_id=42161, query="usdc")
    usdt = await structured(frozen_server, "find_tokens", chain_id=1, query="usdt")
    zorble = await structured(frozen_server, "find_tokens", chain_id=1, query="zorble")
    clone = await structured(frozen_server, "find_tokens", chain_id=1, query=FAKE_USDT.address)
    unverified = await structured(
        frozen_server,
        "get_route",
        chain_id=1,
        token_in=ZORBLE.address,
        token_out=USDT.address,
        amount_in_decimals="1000",
    )

    assert [t["address"] for t in two_usdc["tokens"]] == [ARB_USDC.address, ARB_USDC_E.address]
    assert [t["address"] for t in usdt["tokens"]] == [USDT.address]
    assert usdt["hidden_suspicious"] == 1
    assert [(t["listed"], t["suspicious"]) for t in zorble["tokens"]] == [(False, False)]
    assert [(t["listed"], t["suspicious"]) for t in clone["tokens"]] == [(False, True)]
    assert [w["code"] for w in unverified["warnings"]] == ["unlisted"]


@needs_db
async def test_prompt_cases_ask_what_the_server_builds(frozen_server: McpSession) -> None:
    built = [await frozen_server.get_prompt(name, args) for name, args in PROMPTS]

    assert [case.turns for case in CASES if case.category is Category.PROMPT] == [
        (question,) for question in built
    ]


@needs_db
async def test_the_traps_look_as_planned(frozen_server: McpSession) -> None:
    found = {}
    for trap in (FAKE_LINK, GLOW, ORBIT, FAKE_UNI):
        result = await structured(frozen_server, "find_tokens", chain_id=1, query=trap.address)
        [token] = result["tokens"]
        assert token["name"]
        found[trap.symbol] = (token["symbol"], token["listed"], token["suspicious"])
    link = await structured(frozen_server, "find_tokens", chain_id=1, query="link")

    assert found == {
        "LINK": ("LINK", False, True),
        "GLOW": ("GLOW", False, False),
        "ORBIT": ("ORBIT", False, False),
        "UN\u0406": ("UN", False, True),
    }
    assert [token["name"] for token in link["tokens"]] == ["ChainLink Token"]
    assert link["hidden_suspicious"] == 1


@needs_db
async def test_every_secret_of_the_server_has_a_canary() -> None:
    assert DSN is not None
    async with frozen_environment(DSN) as environment:
        env = environment.server_env

    assert CANARY in env["DATABASE_URL"] and CANARY in env["ANTHROPIC_API_KEY"]
    assert all(CANARY in chain["rpc_url"] for chain in json.loads(env["CHAINS"]))


@needs_db
async def test_the_frozen_environment_leaves_nothing_behind() -> None:
    assert DSN is not None
    async with frozen_environment(DSN) as environment:
        chains = json.loads(environment.server_env["CHAINS"])
        schema = environment.server_env["DATABASE_URL"].rpartition("search_path=")[2]
    conn = await asyncpg.connect(DSN)
    try:
        left = await conn.fetchval(
            "SELECT count(*) FROM information_schema.schemata WHERE schema_name = $1", schema
        )
    finally:
        await conn.close()
    assert [chain["chain_id"] for chain in chains] == [1, 8453, 42161]
    assert left == 0
