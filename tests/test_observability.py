import json
import logging

from pool_prices.chain import stats
from pool_prices.observability import JsonFormatter, Metrics, configure_logging, request_id_var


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
        raise ValueError("нет пула")
    except ValueError:
        import sys

        record = make_record("failed", ())
        record.exc_info = sys.exc_info()
    data = json.loads(JsonFormatter().format(record))
    assert "ValueError: нет пула" in data["exception"]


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


def test_rpc_calls_are_counted_while_subscribed_and_not_after() -> None:
    metrics = Metrics()
    stop = metrics.start_rpc_counting()
    stats.record_rpc_call()
    stats.record_rpc_call()
    stop()
    stats.record_rpc_call()
    assert "rpc_requests_total 2.0" in metrics.render().decode()


def test_metrics_instances_do_not_share_state() -> None:
    first, second = Metrics(), Metrics()
    first.cache_events.labels("hit").inc()
    assert 'quote_cache_events_total{result="hit"} 1.0' in first.render().decode()
    assert "quote_cache_events_total{" not in second.render().decode()
