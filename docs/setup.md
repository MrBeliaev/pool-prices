# Setup and development

How to configure the service, run it without Docker Compose, and work on the code. The shortest
way to try it is the [quick start](../README.md#quick-start).

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- PostgreSQL (tested with 16)
- An HTTP JSON-RPC endpoint for every chain you want to serve
- Docker (optional)

## Configuration

The service reads its settings from environment variables and from a local dotenv file
with the same keys. See [`.env.example`](../.env.example).

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | yes | | PostgreSQL DSN, e.g. `postgres://user:password@localhost:5432/pool_prices` |
| `CHAINS` | yes | | JSON array of chains, see below |
| `REQUEST_TIMEOUT_SECONDS` | no | `10` | Default RPC timeout for chains that do not set their own |
| `CACHE_TTL_SECONDS` | no | `3` | How long identical quote/route results are cached |
| `INTERMEDIATES_TTL` | no | `60` | How long the list of intermediate tokens is cached (`0` disables) |
| `TOKEN_LISTS` | no | `[]` | JSON array of token lists to sync, see [Token lists](database.md#token-lists) |
| `LOG_LEVEL` | no | `INFO` | Python log level |
| `LOG_JSON` | no | `false` | One JSON object per log line |
| `TEST_DATABASE_URL` | tests only | | Enables integration and end-to-end tests |
| `EVAL_DATABASE_URL` | evals only | | Database in which an [eval](evals.md) creates its temporary schema |

The assistant has [settings of its own](assistant.md).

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
migrations to an existing one. The API serves Ethereum mainnet and Base through public RPC nodes
unless `CHAINS` is set in the shell or in `.env`. Load the reference data of both chains:

```bash
docker compose exec -T db psql -U pool_prices pool_prices < sql/seeds/1.sql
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

## Development

```bash
uv sync
make hooks        # install pre-commit hooks: ruff, mypy, whitespace, private keys
make check        # ruff, ruff format --check, mypy (src, tests, evals), pytest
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

pytest skips those tests when `TEST_DATABASE_URL` is not set. The tests talk to in-process
fakes instead of real RPC nodes and the Claude API, so they need no network access and no key.

### Layout

```
src/pool_prices/
  api.py               FastAPI app, lifespan, endpoints
  mcp_server.py        MCP server: list_chains, find_tokens, get_quote, get_route
  assistant/           console assistant: MCP session, agent loop, guard, prices, prompt cache, CLI
  runtime.py           builds the quote provider for the API and the MCP server
  service.py           quote and route search, readiness
  caching_service.py   result cache with single-flight
  config.py            settings and CHAINS parsing
  db.py                PostgreSQL queries
  migrate.py           migration runner
  token_lists.py       token list sync
  units.py             conversion between whole tokens and smallest units
  observability.py     logging, metrics, request ids
  logsafe.py           error descriptions without URLs
  retry.py             retries with backoff for RPC calls
  chain/               RPC clients, chain registry, Multicall3
  dex/                 Uniswap V2 / V3 / V4 quoters
sql/
  schema.sql           full schema for new databases
  migrations/          changes for existing databases
  seeds/               per-chain reference data
evals/
  datasets/            eval cases: v1.jsonl, safety.jsonl (attacks), languages.jsonl (Spanish, German)
  environment.py       frozen tokens, pools and fake chains
  checks.py            checks of one run
  rubric.md, judge.py  LLM judge; digest.py makes its input
  calibrate.py         compares the judge with a person's labels
  runner.py, report.py runs the cases, summary and table
docs/                  one document per topic
  demo/                script that records the demo
tests/
```
