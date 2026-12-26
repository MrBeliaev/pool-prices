# HTTP API

Interactive docs: `/docs` (OpenAPI schema at `/openapi.json`).

Token amounts are integers in the token's smallest unit. The API sends and returns them as
strings, because they do not fit into a JSON number.

## `GET /v1/quote`

Best single-pool quote and the alternatives, ranked by `amount_out`.

| Parameter | Description |
|---|---|
| `chain_id` | EVM chain id, one of `GET /v1/chains` |
| `token_in`, `token_out` | Token addresses (any case) |
| `amount_in` | Amount of `token_in`, in its smallest unit |

```json
{
  "best": {
    "pool": {"address": "0x...", "dex_id": 1, "fee": 3000, "tokens": [...]},
    "token_in": {"chain_id": 1, "address": "0x...", "symbol": "WETH", "decimals": 18},
    "token_out": {"chain_id": 1, "address": "0x...", "symbol": "USDC", "decimals": 6},
    "amount_in": "1000000000000000000",
    "amount_out": "1993006486",
    "pool_liquidity_out": "4000000000000",
    "amount_in_decimals": "1",
    "amount_out_decimals": "1993.006486",
    "rate": "1993.006486"
  },
  "alternatives": [],
  "block_number": 21000000,
  "warnings": []
}
```

`amount_in_decimals` and `amount_out_decimals` are the same amounts in whole tokens, `rate` is
the amount of `token_out` per one `token_in`.

`warnings` has an item (`code`, `address`, `message`) for `token_in` or `token_out` when the
token is not trusted: `suspicious` means it looks like a fake of a known token, `unlisted`
means that no token list contains it.

All quotes of one response are read at the same `block_number`.

## `GET /v1/route`

Same parameters. Returns the best route, direct or through one intermediate token, and the
alternatives. Each route has `token_in`, `token_out`, `amount_in`, `amount_out`, the same
human-readable fields as a quote, and `hops` (a list of quotes); all hops are read at the same
block. `warnings` covers only the two ends of the route.

## `GET /v1/chains`

```json
{"chains": [{"chain_id": 1}, {"chain_id": 8453}]}
```

## `GET /health`

Liveness: `200 {"status": "ok"}` while the process is up.

## `GET /ready`

Readiness of the database and of every chain's RPC:

```json
{"ready": true, "db": true, "rpc": {"1": true, "8453": false}}
```

The endpoint returns `503` only when the database is down or every chain is down. One
failing chain does not take the service out of rotation.

## Caching

- The result of a quote or a route is kept for `CACHE_TTL_SECONDS` (3 by default). The key is the kind
  of request, the chain, both addresses in lower case and the amount.
- Identical requests that arrive while the first one is still running wait for its result instead of
  asking the RPC node again (single-flight). A client that disconnects does not cancel the work for the
  others.
- `quote_cache_events_total` counts the three outcomes: `hit`, `miss` and `shared`.

The MCP server uses the same cache in its own process.

## Errors

Errors share one shape: `{"error": "<code>", "detail": "<message>"}`.

| Status | `error` | When |
|---|---|---|
| 404 | `no_route` | No pools or no liquidity for the pair on that chain |
| 422 | `unsupported_chain` | `chain_id` is not in `CHAINS`; `detail` lists the supported ones |
| 422 | `unsupported_pair` | Same token on both sides, amount too large for the protocol |
| 422 | (FastAPI validation) | Malformed address, amount or `chain_id` |
| 502 | `upstream_failed` | The chain's RPC failed or timed out |

## `GET /metrics`

Prometheus metrics:

| Metric | Labels |
|---|---|
| `http_requests_total` | `method`, `path` (route template), `status`, `chain` |
| `http_request_duration_seconds` | `path`, `chain` |
| `rpc_requests_total` | `chain` (includes retries) |
| `quote_cache_events_total` | `result`: `hit`, `miss`, `shared` |

`chain` is a configured chain id, `none` when the request has no `chain_id`, or `unknown`
otherwise, so arbitrary user input cannot create new time series.

Every response carries an `x-request-id` header (taken from the request or generated), which
also appears in JSON logs.
