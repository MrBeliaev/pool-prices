import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from pydantic_settings import SettingsError

from pool_prices.config import MULTICALL_ADDRESS, ChainConfig, Settings, TokenListSource

DATABASE_URL = "postgresql://user:pass@localhost/db"
MAINNET_RPC = "http://localhost:8545"
BASE_RPC = "http://localhost:8546"
ZKSYNC_MULTICALL = "0xF9cda624FBC7e059355ce98a31693d299FACd963"

INVALID_CONFIG = (ValidationError, SettingsError)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Values from the developer's shell must not leak into the tests."""
    for key in list(os.environ):
        upper = key.upper()
        if upper.startswith("CHAINS") or upper in {
            "DATABASE_URL",
            "RPC_URL",
            "MULTICALL_ADDRESS",
            "REQUEST_TIMEOUT_SECONDS",
            "INTERMEDIATES_TTL",
            "TOKEN_LISTS",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    yield


def set_chains(monkeypatch: pytest.MonkeyPatch, chains: list[dict[str, Any]]) -> None:
    monkeypatch.setenv("CHAINS", json.dumps(chains))


def settings() -> Settings:
    return Settings(_env_file=None)


# --- valid CHAINS ---


def test_single_chain_with_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])

    s = settings()

    assert s.database_url == DATABASE_URL
    assert s.chains == [ChainConfig(chain_id=1, rpc_url=MAINNET_RPC)]
    assert s.chains[0].multicall_address == MULTICALL_ADDRESS
    assert s.chains[0].request_timeout_seconds is None
    assert s.request_timeout_seconds == 10.0
    assert s.log_level == "INFO"


def test_several_chains_keep_declared_order(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(
        monkeypatch,
        [
            {"chain_id": 8453, "rpc_url": BASE_RPC, "request_timeout_seconds": 3},
            {"chain_id": 1, "rpc_url": MAINNET_RPC},
        ],
    )

    s = settings()

    assert s.chain_ids == (8453, 1)
    assert s.chain(8453).rpc_url == BASE_RPC
    assert s.chain(8453).request_timeout_seconds == 3.0
    assert s.chain(1).rpc_url == MAINNET_RPC


def test_chain_id_given_as_string_is_coerced(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(monkeypatch, [{"chain_id": "8453", "rpc_url": BASE_RPC}])

    assert settings().chain_ids == (8453,)


def test_chain_can_override_multicall_address(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(
        monkeypatch,
        [{"chain_id": 324, "rpc_url": BASE_RPC, "multicall_address": ZKSYNC_MULTICALL}],
    )

    assert settings().chain(324).multicall_address == ZKSYNC_MULTICALL


def test_chains_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL")
    chains = json.dumps(
        [{"chain_id": 1, "rpc_url": MAINNET_RPC}, {"chain_id": 8453, "rpc_url": BASE_RPC}]
    )
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"DATABASE_URL={DATABASE_URL}\nCHAINS={chains}\nTEST_DATABASE_URL=postgresql://ignored\n"
    )

    s = Settings(_env_file=env_file)

    assert s.database_url == DATABASE_URL
    assert {c.chain_id: c.rpc_url for c in s.chains} == {1: MAINNET_RPC, 8453: BASE_RPC}


def test_chains_in_env_file_may_be_quoted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chains = json.dumps([{"chain_id": 1, "rpc_url": MAINNET_RPC}])
    env_file = tmp_path / ".env"
    env_file.write_text(f"CHAINS='{chains}'\n")

    assert Settings(_env_file=env_file).chain_ids == (1,)


def test_chain_config_is_immutable() -> None:
    chain = ChainConfig(chain_id=1, rpc_url=MAINNET_RPC)

    with pytest.raises(ValidationError):
        chain.rpc_url = BASE_RPC  # type: ignore[misc]


# --- only CHAINS is supported ---


def test_legacy_rpc_url_alone_is_not_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RPC_URL", MAINNET_RPC)

    with pytest.raises(ValidationError, match="(?i)chains"):
        settings()


def test_legacy_rpc_url_is_ignored_when_chains_are_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RPC_URL", "http://stale-rpc")
    set_chains(monkeypatch, [{"chain_id": 8453, "rpc_url": BASE_RPC}])

    s = settings()

    assert s.chain_ids == (8453,)
    assert not hasattr(s, "rpc_url")


def test_nested_chain_env_vars_are_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAINS__1__RPC_URL", MAINNET_RPC)

    with pytest.raises(ValidationError, match="(?i)chains"):
        settings()


def test_settings_have_no_global_multicall_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MULTICALL_ADDRESS", ZKSYNC_MULTICALL)
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])

    s = settings()

    assert not hasattr(s, "multicall_address")
    assert s.chain(1).multicall_address == MULTICALL_ADDRESS


# --- configuration errors ---


def test_database_url_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL")
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])

    with pytest.raises(ValidationError, match="database_url"):
        settings()


def test_chains_are_required() -> None:
    with pytest.raises(ValidationError, match="(?i)chains"):
        settings()


def test_empty_chains_list_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(monkeypatch, [])

    with pytest.raises(ValidationError, match="(?i)chains"):
        settings()


@pytest.mark.parametrize(
    "raw",
    ["not json", '{"chain_id": 1, "rpc_url": "http://x"}', '[{"chain_id": 1,'],
    ids=["not-json", "object-not-array", "truncated"],
)
def test_chains_must_be_a_json_array(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("CHAINS", raw)

    with pytest.raises(INVALID_CONFIG):
        settings()


def test_duplicate_chain_id_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(
        monkeypatch,
        [{"chain_id": 1, "rpc_url": MAINNET_RPC}, {"chain_id": 1, "rpc_url": BASE_RPC}],
    )

    with pytest.raises(ValidationError, match="duplicate chain_id"):
        settings()


@pytest.mark.parametrize(
    "chain",
    [
        {"rpc_url": MAINNET_RPC},
        {"chain_id": 0, "rpc_url": MAINNET_RPC},
        {"chain_id": -1, "rpc_url": MAINNET_RPC},
        {"chain_id": "mainnet", "rpc_url": MAINNET_RPC},
        {"chain_id": 1},
        {"chain_id": 1, "rpc_url": ""},
        {"chain_id": 1, "rpc_url": MAINNET_RPC, "multicall_address": "0x1234"},
        {"chain_id": 1, "rpc_url": MAINNET_RPC, "multicall_address": "not an address"},
        {"chain_id": 1, "rpc_url": MAINNET_RPC, "request_timeout_seconds": 0},
        {"chain_id": 1, "rpc_url": MAINNET_RPC, "request_timeout_seconds": -1},
        {"chain_id": 1, "rpc_url": MAINNET_RPC, "rpc_ur1": "typo"},
    ],
    ids=[
        "no-chain-id",
        "zero-chain-id",
        "negative-chain-id",
        "non-numeric-chain-id",
        "no-rpc",
        "empty-rpc",
        "short-multicall",
        "bad-multicall",
        "zero-timeout",
        "negative-timeout",
        "unknown-key",
    ],
)
def test_invalid_chain_entry_is_rejected(
    monkeypatch: pytest.MonkeyPatch, chain: dict[str, Any]
) -> None:
    set_chains(monkeypatch, [chain])

    with pytest.raises(ValidationError):
        settings()


# --- helpers ---


def test_chain_lookup_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])

    s = settings()

    assert s.chain(1).chain_id == 1
    with pytest.raises(KeyError):
        s.chain(56)


def test_timeout_for_uses_chain_override_or_global(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REQUEST_TIMEOUT_SECONDS", "7")
    set_chains(
        monkeypatch,
        [
            {"chain_id": 1, "rpc_url": MAINNET_RPC},
            {"chain_id": 8453, "rpc_url": BASE_RPC, "request_timeout_seconds": 2},
        ],
    )

    s = settings()

    assert s.timeout_for(1) == 7.0
    assert s.timeout_for(8453) == 2.0
    with pytest.raises(KeyError):
        s.timeout_for(56)


def test_intermediates_ttl_zero_is_allowed_negative_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])
    monkeypatch.setenv("INTERMEDIATES_TTL", "0")
    assert settings().intermediates_ttl == 0

    monkeypatch.setenv("INTERMEDIATES_TTL", "-1")
    with pytest.raises(ValidationError):
        settings()


# --- TOKEN_LISTS ---

UNISWAP_LIST = {"source": "uniswap", "url": "https://tokens.uniswap.org"}


def set_token_lists(monkeypatch: pytest.MonkeyPatch, lists: list[dict[str, Any]]) -> None:
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])
    monkeypatch.setenv("TOKEN_LISTS", json.dumps(lists))


def test_token_lists_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])

    assert settings().token_lists == []


def test_token_lists_are_parsed_from_json(monkeypatch: pytest.MonkeyPatch) -> None:
    second = {"source": "coin_gecko-2", "url": "https://example.org/list.json"}
    set_token_lists(monkeypatch, [UNISWAP_LIST, second])

    lists = settings().token_lists

    assert [item.source for item in lists] == ["uniswap", "coin_gecko-2"]
    assert str(lists[0].url) == "https://tokens.uniswap.org/"


def test_token_lists_must_be_json(monkeypatch: pytest.MonkeyPatch) -> None:
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])
    monkeypatch.setenv("TOKEN_LISTS", '[{source: "uniswap", url: "https://tokens.uniswap.org"}]')

    with pytest.raises(INVALID_CONFIG):
        settings()


@pytest.mark.parametrize(
    "url",
    ["http://tokens.uniswap.org", "ftp://tokens.uniswap.org", "tokens.uniswap.org"],
)
def test_token_list_url_must_be_https(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    set_token_lists(monkeypatch, [{"source": "uniswap", "url": url}])

    with pytest.raises(INVALID_CONFIG):
        settings()


@pytest.mark.parametrize("source", ["", "Uniswap", "uni swap", "-uniswap", "_x", "a" * 33, "ü"])
def test_token_list_source_name_is_restricted(monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    set_token_lists(monkeypatch, [{"source": source, "url": "https://tokens.uniswap.org"}])

    with pytest.raises(INVALID_CONFIG):
        settings()


def test_token_list_rejects_unknown_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    set_token_lists(monkeypatch, [UNISWAP_LIST | {"chain_id": 1}])

    with pytest.raises(INVALID_CONFIG):
        settings()


def test_duplicate_token_list_source_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    other_url = {"source": "uniswap", "url": "https://example.org/list.json"}
    set_token_lists(monkeypatch, [UNISWAP_LIST, other_url])

    with pytest.raises(INVALID_CONFIG, match="duplicate source"):
        settings()


def test_manual_source_is_reserved_for_seeds(monkeypatch: pytest.MonkeyPatch) -> None:
    set_token_lists(monkeypatch, [{"source": "manual", "url": "https://example.org/list.json"}])

    with pytest.raises(INVALID_CONFIG, match="reserved"):
        settings()


def test_token_list_source_is_immutable() -> None:
    source = TokenListSource.model_validate(UNISWAP_LIST)

    with pytest.raises(ValidationError):
        source.source = "other"  # type: ignore[misc]


def test_dotenv_file_is_not_read_by_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """conftest.no_dotenv: a broken developer .env must not break the test suite."""
    set_chains(monkeypatch, [{"chain_id": 1, "rpc_url": MAINNET_RPC}])
    (tmp_path / ".env").write_text("TOKEN_LISTS=[{not json}]\n")
    monkeypatch.chdir(tmp_path)

    assert Settings().token_lists == []
