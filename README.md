# pool-prices

[![CI](https://github.com/MrBeliaev/pool-prices/actions/workflows/ci.yml/badge.svg)](https://github.com/MrBeliaev/pool-prices/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Coverage gate 95%](https://img.shields.io/badge/coverage%20gate-95%25-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Async HTTP service that returns DEX swap quotes across pools, ranked best to worst.
It serves several EVM chains at once. Each request goes to the RPC node of its own chain,
and every read for that request uses the same block.

- Protocols: Uniswap V2 (and forks), Uniswap V3, Uniswap V4 (pools without hooks by default).
- Direct quotes and two-hop routes through configurable intermediate tokens.
- RPC reads go out in batches through [Multicall3](https://www.multicall3.com/).
- Pools, tokens and DEXes live in PostgreSQL; the database guarantees that a pool,
  its DEX and its tokens always belong to the same chain.
- The same quotes are available to Claude and other MCP clients through an
  [MCP server](#mcp-server).

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- PostgreSQL (tested with 16)
- An HTTP JSON-RPC endpoint for every chain you want to serve
- Docker (optional)

## Configuration

The service reads its settings from environment variables and from a local dotenv file
with the same keys. See [`.env.example`](.env.example).

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | yes | | PostgreSQL DSN, e.g. `postgres://user:password@localhost:5432/pool_prices` |
| `CHAINS` | yes | | JSON array of chains, see below |
| `REQUEST_TIMEOUT_SECONDS` | no | `10` | Default RPC timeout for chains that do not set their own |
| `CACHE_TTL_SECONDS` | no | `3` | How long identical quote/route results are cached |
| `INTERMEDIATES_TTL` | no | `60` | How long the list of intermediate tokens is cached (`0` disables) |
| `LOG_LEVEL` | no | `INFO` | Python log level |
| `LOG_JSON` | no | `false` | One JSON object per log line |
| `TEST_DATABASE_URL` | tests only | | Enables integration and end-to-end tests |

### `CHAINS`

A JSON array with one object per chain:

```bash
CHAINS=[{"chain_id": 1, "rpc_url": "https://eth.drpc.org"}, {"chain_id": 8453, "rpc_url": "https://mainnet.base.org", "request_timeout_seconds": 5}]
```

| Field | Required | Default | Description |
|---|---|---|---|
| `chain_id` | yes | | EVM chain id, unique within the array |
| `rpc_url` | yes | | HTTP JSON-RPC endpoint of that chain |
| `multicall_address` | no | `0xcA11bde05977b3631167028862bE2a173976CA11` | Multicall3 address, if the chain uses a different one |
| `request_timeout_seconds` | no | `REQUEST_TIMEOUT_SECONDS` | RPC timeout for this chain |

Notes:

- The service rejects unknown keys, so a typo fails at startup instead of being ignored.
- Write the value **without surrounding quotes** in env files used by
  `docker run --env-file`: Docker passes quotes through literally.
- At startup the service asks every RPC for its chain id. If an RPC reports a different
  chain, the service refuses to start. If an RPC is unreachable, the service logs a warning
  and keeps serving the other chains.
- RPC URLs often contain API keys: the service never logs them.

## Running locally

```bash
uv sync
uv run python -m pool_prices.migrate init      # new, empty database
uv run uvicorn --factory pool_prices.api:create_app --port 8000
```

```bash
curl -s localhost:8000/v1/chains
curl -s "localhost:8000/v1/quote?chain_id=1&token_in=0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2&token_out=0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48&amount_in=1000000000000000000"
```

## Running with Docker Compose

The quickest way to try the service: PostgreSQL, migrations and the API in one command.

```bash
make up                       # docker compose up --build -d
curl -s localhost:8000/ready
make down                     # add -v to `docker compose down` to drop the database
```

The `migrate` service builds a new database from `sql/schema.sql` and applies pending
migrations to an existing one. The API serves Ethereum mainnet through a public RPC unless
`CHAINS` is set in the environment. Load reference data with a seed, for example:

```bash
docker compose exec -T db psql -U pool_prices pool_prices < sql/seeds/8453.sql
```

## Running the image alone

```bash
make docker-build
make docker-run
```

`make docker-run` publishes port 8000 and rewrites `localhost` in `DATABASE_URL` to
`host.docker.internal`, so a PostgreSQL running on the host is reachable from the container.
The image has a health check on `/health`, and its base images are pinned by digest.

Apply migrations with the same image before starting a new version:

```bash
docker run --rm -e DATABASE_URL=... pool-prices python -m pool_prices.migrate
```

## Database

The schema lives in [`sql/schema.sql`](sql/schema.sql); changes for existing databases live
in [`sql/migrations/`](sql/migrations). Make every schema change in both places; a test
checks that they produce the same structure.

```bash
python -m pool_prices.migrate                 # apply pending migrations (same as `make migrate`)
python -m pool_prices.migrate init            # empty database: schema.sql, mark all migrations applied
python -m pool_prices.migrate status          # list applied and pending migrations
python -m pool_prices.migrate mark 001 002    # record migrations that were applied by hand
```

- Applied versions are stored in the `schema_migrations` table.
- Each migration runs in its own transaction, so a failed migration leaves nothing behind.
  Migration files therefore must not contain `BEGIN` / `COMMIT`.
- A PostgreSQL advisory lock lets only one migrator run at a time.
- `--sql-dir` points to another `sql/` directory (default: `sql` in the working directory).
- Migrations need only `DATABASE_URL`.

### Data model

| Table | Content |
|---|---|
| `dexes` | One row per DEX deployment: `protocol` (`uniswap_v2`, `uniswap_v3`, `uniswap_v4`), `chain_id`, factory, quoter, default fee (V2) |
| `tokens` | `chain_id`, address, symbol, decimals, `is_intermediate` |
| `pools` | Pool address (V4: 32-byte pool id), DEX, fee, V4 `tick_spacing` and `hooks` |
| `pool_tokens` | Tokens of each pool, in pool order |

Rules enforced by the database:

- A pool's DEX and all its tokens are on the same chain (composite foreign keys).
  `chain_id` of `pools` and `pool_tokens` is filled automatically when omitted.
- Addresses are stored lowercase.
- A V2 DEX has a default fee, other protocols set the fee per pool.
- V4 pools have `tick_spacing` and `hooks`, other pools have neither.

### Adding a chain

1. Write a seed file `sql/seeds/<chain_id>.sql` with the chain's DEXes, tokens, pools and
   pool tokens; use [`sql/seeds/8453.sql`](sql/seeds/8453.sql) (Base) as an example.
   Take factory and quoter addresses from the official deployment docs of each DEX,
   lowercase. Seeds are idempotent, so they can be re-applied.
2. Apply it: `psql "$DATABASE_URL" -f sql/seeds/<chain_id>.sql`.
3. Add the chain to `CHAINS` and restart the service.

### Intermediate tokens

Two-hop routes go through tokens flagged as intermediate on the requested chain:

```sql
UPDATE tokens SET is_intermediate = true WHERE chain_id = 8453 AND address = '0x...';
```

The service picks the change up within `INTERMEDIATES_TTL` seconds, without a restart.

## API

Interactive docs: `/docs` (OpenAPI schema at `/openapi.json`).

Token amounts are integers in the token's smallest unit. The API sends and returns them as
strings, because they do not fit into a JSON number.

### `GET /v1/quote`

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
    "pool_liquidity_out": "4000000000000"
  },
  "alternatives": [],
  "block_number": 21000000
}
```

All quotes of one response are read at the same `block_number`.

### `GET /v1/route`

Same parameters. Returns the best route, direct or through one intermediate token, and the
alternatives. Each route has `token_in`, `token_out`, `amount_in`, `amount_out` and `hops`
(a list of quotes); all hops are read at the same block.

### `GET /v1/chains`

```json
{"chains": [{"chain_id": 1}, {"chain_id": 8453}]}
```

### `GET /health`

Liveness: `200 {"status": "ok"}` while the process is up.

### `GET /ready`

Readiness of the database and of every chain's RPC:

```json
{"ready": true, "db": true, "rpc": {"1": true, "8453": false}}
```

The endpoint returns `503` only when the database is down or every chain is down. One
failing chain does not take the service out of rotation.

### Errors

Errors share one shape: `{"error": "<code>", "detail": "<message>"}`.

| Status | `error` | When |
|---|---|---|
| 404 | `no_route` | No pools or no liquidity for the pair on that chain |
| 422 | `unsupported_chain` | `chain_id` is not in `CHAINS`; `detail` lists the supported ones |
| 422 | `unsupported_pair` | Same token on both sides, amount too large for the protocol |
| 422 | (FastAPI validation) | Malformed address, amount or `chain_id` |
| 502 | `upstream_failed` | The chain's RPC failed or timed out |

### `GET /metrics`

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

## MCP server

`pool-prices-mcp` exposes the quote service to Claude and other
[Model Context Protocol](https://modelcontextprotocol.io) clients over stdio. It uses the
same settings, database and RPC clients as the HTTP API, and needs no HTTP server running.

| Tool | Arguments | Returns |
|---|---|---|
| `list_chains` | none | Configured chain ids, in `CHAINS` order |
| `get_quote` | `chain_id`, `token_in`, `token_out`, `amount_in` | Same body as `GET /v1/quote` |
| `get_route` | `chain_id`, `token_in`, `token_out`, `amount_in` | Same body as `GET /v1/route` |

All tools are read-only. As in the HTTP API, `amount_in` and every amount in the result are
integer strings in the token's smallest unit. Invalid arguments are rejected before any
database or RPC call. Errors such as an unsupported chain or a pair without pools come back
to the client as tool errors with the same message as the HTTP `detail`; any other failure
is reported only as an internal error and logged by type, so RPC URLs with API keys never
reach the client or the logs.

### Connecting Claude Code

```bash
claude mcp add pool-prices \
  -e DATABASE_URL='postgres://user:password@localhost:5432/pool_prices' \
  -e CHAINS='[{"chain_id": 1, "rpc_url": "https://eth.drpc.org"}]' \
  -- uv run --directory /path/to/pool-prices pool-prices-mcp
```

The client starts the server in its own working directory, so pass the settings with `-e`
(or rely on a dotenv file in the directory given to `uv run --directory`). The database must
already have its schema: run `python -m pool_prices.migrate` first.

For Claude Desktop, add the same command to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "pool-prices": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/pool-prices", "pool-prices-mcp"],
      "env": {
        "DATABASE_URL": "postgres://user:password@localhost:5432/pool_prices",
        "CHAINS": "[{\"chain_id\": 1, \"rpc_url\": \"https://eth.drpc.org\"}]"
      }
    }
  }
}
```

### Behaviour

- Startup checks every RPC's chain id, exactly like the HTTP service: a mismatch stops the
  server, an unreachable RPC only logs a warning.
- stdout carries the MCP protocol, so the server logs only to stderr.
- Results are cached for `CACHE_TTL_SECONDS`, the same as in the HTTP API.

### Trying the tools in the MCP Inspector

```bash
uv run mcp dev src/pool_prices/mcp_server.py
```

This starts the [MCP Inspector](https://github.com/modelcontextprotocol/inspector) in the
browser. It needs the dev dependencies (`uv sync`) and Node.js, because the Inspector is
fetched with `npx`. Run it from the project directory, so the local dotenv file with
`DATABASE_URL` and `CHAINS` is picked up. In the Inspector, connect, open **Tools**, list
them and call `list_chains`, then `get_quote` with `amount_in` as a string, for example
`"1000000000000000000"` for 1 WETH.

`mcp dev` imports `mcp_server.py` by its file path, under a module name that is missing
from `sys.modules`. A parametrized pydantic generic evaluated at import time, such as
`Context[Runtime, Any]`, then fails with `KeyError: 'server_module'`. Tool parameters
therefore use the `ToolContext` alias, which is parametrized for mypy only; keep using it in
new tools. A test loads the file the same way and fails if this breaks.

## Development

```bash
uv sync
make hooks        # install pre-commit hooks: ruff, mypy, whitespace, private keys
make check        # ruff, ruff format --check, mypy (src and tests), pytest
make coverage     # tests with a branch coverage report; fails below 95%
```

CI runs the same checks on every push and pull request, then builds the Docker image and
smoke-tests the Compose stack. Dependabot keeps Python packages, base images and GitHub
Actions up to date.

Integration and end-to-end tests need a PostgreSQL database; each test works in its own
temporary schema and drops it afterwards:

```bash
export TEST_DATABASE_URL=postgres://user:password@localhost:5432/pool_prices_test
uv run pytest
```

pytest skips those tests when `TEST_DATABASE_URL` is not set. The tests talk to an
in-process fake instead of real RPC nodes, so they need no network access.

### Layout

```
src/pool_prices/
  api.py               FastAPI app, lifespan, endpoints
  mcp_server.py        MCP server: list_chains, get_quote, get_route
  runtime.py           builds the quote provider for the API and the MCP server
  service.py           quote and route search, readiness
  caching_service.py   result cache with single-flight
  config.py            settings and CHAINS parsing
  db.py                PostgreSQL queries
  migrate.py           migration runner
  observability.py     logging, metrics, request ids
  logsafe.py           error descriptions without URLs
  retry.py             retries with backoff for RPC calls
  chain/               RPC clients, chain registry, Multicall3
  dex/                 Uniswap V2 / V3 / V4 quoters
sql/
  schema.sql           full schema for new databases
  migrations/          changes for existing databases
  seeds/               per-chain reference data
tests/
```

## License

[MIT](LICENSE)
