import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime

from fastapi import FastAPI, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)

from pool_prices.chain import stats

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO", *, json_format: bool = True) -> None:
    handler = logging.StreamHandler()
    if json_format:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.getLogger("web3").setLevel(logging.WARNING)


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "http_requests_total",
            "HTTP requests",
            ["method", "path", "status", "chain"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "http_request_duration_seconds",
            "HTTP latency",
            ["path", "chain"],
            registry=self.registry,
        )
        self.cache_events = Counter(
            "quote_cache_events_total", "Cache events", ["result"], registry=self.registry
        )
        self.rpc_calls = Counter(
            "rpc_requests_total",
            "Requests sent to the RPC node (including retries)",
            ["chain"],
            registry=self.registry,
        )

    def start_rpc_counting(self) -> Callable[[], None]:
        def listener(chain: str) -> None:
            self.rpc_calls.labels(chain).inc()

        stats.add_listener(listener)
        return lambda: stats.remove_listener(listener)

    def render(self) -> bytes:
        return generate_latest(self.registry)


METRICS_CONTENT_TYPE = CONTENT_TYPE_LATEST


def chain_label(request: Request) -> str:
    raw = request.query_params.get("chain_id")
    if raw is None:
        return "none"
    registry = getattr(request.app.state, "chains", None)
    if registry is not None and raw.isdecimal() and int(raw) in registry:
        return str(int(raw))
    return "unknown"


def install_middleware(app: FastAPI, metrics: Metrics) -> None:
    @app.middleware("http")
    async def observe(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["x-request-id"] = request_id
            return response
        finally:
            route = request.scope.get("route")
            path = route.path if route else "unmatched"
            chain = chain_label(request)
            metrics.requests.labels(request.method, path, str(status), chain).inc()
            metrics.latency.labels(path, chain).observe(time.perf_counter() - started)
            request_id_var.reset(token)
