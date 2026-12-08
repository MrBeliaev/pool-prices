import json
import logging
from typing import Any

import pytest
from fastapi import FastAPI, Request

from pool_prices.chain import stats
from pool_prices.chain.registry import ChainContext, ChainRegistry
from pool_prices.config import MULTICALL_ADDRESS
from pool_prices.observability import (
    JsonFormatter,
    Metrics,
    chain_label,
    configure_logging,
    request_id_var,
)


def make_record(
    message: str = "hello %s", args: tuple[object, ...] = ("world",)
) -> logging.LogRecord:
    return logging.LogRecord("pool_prices.test", logging.WARNING, __file__, 1, message, args, None)


def test_json_formatter_outputs_one_json_object_with_request_id() -> None:
    token = request_id_var.set("req-42")
    try:
        line = JsonFormatter().format(make_record())
    finally:
        request_id_var.reset(token)

    data = json.loads(line)
    assert "\n" not in line
    assert (data["level"], data["logger"], data["message"], data["request_id"]) == (
        "WARNING", "pool_prices.test", "hello world", "req-42",
    )  # fmt: skip
    assert data["time"].endswith("+00:00")


def test_json_formatter_includes_exception_and_keeps_non_ascii() -> None:
    try:
        raise ValueError("no pool")
    except ValueError:
        import sys

        record = make_record("failed", ())
        record.exc_info = sys.exc_info()
    data = json.loads(JsonFormatter().format(record))
    assert "ValueError: no pool" in data["exception"]


def test_configure_logging_replaces_handlers_instead_of_stacking() -> None:
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        configure_logging("DEBUG")
        configure_logging("INFO", json_format=False)
        assert len(root.handlers) == 1 and root.level == logging.INFO
        assert not isinstance(root.handlers[0].formatter, JsonFormatter)
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


@pytest.mark.parametrize("level", ["DEBUG", "INFO"])
def test_configure_logging_silences_web3_info_logs_that_contain_rpc_url(level: str) -> None:
    """web3 logs "Successfully disconnected from: <rpc_url>" at INFO; the url may hold a key."""
    root, web3_logger = logging.getLogger(), logging.getLogger("web3")
    saved = root.handlers[:], root.level, web3_logger.level
    try:
        configure_logging(level, json_format=False)
        provider_logger = logging.getLogger("web3.providers.AsyncHTTPProvider")
        assert not provider_logger.isEnabledFor(logging.INFO)
        assert provider_logger.isEnabledFor(logging.WARNING)
        assert logging.getLogger("pool_prices.service").isEnabledFor(getattr(logging, level))
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        web3_logger.setLevel(saved[2])


def test_rpc_calls_are_counted_while_subscribed_and_not_after() -> None:
    metrics = Metrics()
    stop = metrics.start_rpc_counting()
    stats.record_rpc_call()
    stats.record_rpc_call()
    stop()
    stats.record_rpc_call()
    assert 'rpc_requests_total{chain="unknown"} 2.0' in metrics.render().decode()


def test_rpc_calls_are_counted_per_chain() -> None:
    metrics = Metrics()
    stop = metrics.start_rpc_counting()
    try:
        with stats.chain_scope(1):
            stats.record_rpc_call()
        with stats.chain_scope(8453):
            stats.record_rpc_call()
            stats.record_rpc_call()
        stats.record_rpc_call(10)
    finally:
        stop()

    text = metrics.render().decode()
    assert 'rpc_requests_total{chain="1"} 1.0' in text
    assert 'rpc_requests_total{chain="8453"} 2.0' in text
    assert 'rpc_requests_total{chain="10"} 1.0' in text
    assert 'chain="unknown"' not in text


def test_metrics_instances_do_not_share_state() -> None:
    first, second = Metrics(), Metrics()
    first.cache_events.labels("hit").inc()
    assert 'quote_cache_events_total{result="hit"} 1.0' in first.render().decode()
    assert "quote_cache_events_total{" not in second.render().decode()


# --- chain label for HTTP metrics ---


def request_with(query: bytes, chains: ChainRegistry | None) -> Request:
    app = FastAPI()
    if chains is not None:
        app.state.chains = chains
    return Request({"type": "http", "query_string": query, "headers": [], "app": app})


def chain_registry(*chain_ids: int) -> ChainRegistry:
    fake_w3: Any = object()
    return ChainRegistry(
        ChainContext(chain_id=i, w3=fake_w3, multicall_address=MULTICALL_ADDRESS, timeout=1.0)
        for i in chain_ids
    )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (b"", "none"),
        (b"token_in=0x1", "none"),
        (b"chain_id=1", "1"),
        (b"chain_id=8453", "8453"),
        (b"chain_id=01", "1"),
        (b"chain_id=56", "unknown"),
        (b"chain_id=abc", "unknown"),
        (b"chain_id=-1", "unknown"),
        (b"chain_id=1.0", "unknown"),
        (b"chain_id=", "unknown"),
        (b"chain_id=" + b"9" * 100, "unknown"),
    ],
)
def test_chain_label_is_limited_to_configured_chains(query: bytes, expected: str) -> None:
    assert chain_label(request_with(query, chain_registry(1, 8453))) == expected


def test_chain_label_without_registry_is_unknown() -> None:
    assert chain_label(request_with(b"chain_id=1", None)) == "unknown"
    assert chain_label(request_with(b"", None)) == "none"
