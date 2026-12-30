# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- **MCP resources**: the configured chains, the trust rules, a token card and the intermediate tokens of a
  chain.
- **MCP prompts**: `compare_chains`, `check_token` and `best_route`, with strictly checked arguments.
- **Assistant commands** `/help`, `/prompts`, `/prompt`, `/resources`, `/read` and `/attach`.
- The `chains` table with names and types of chains, and `tokens.is_wrapped_native`. The seeds fill both
  (migration 006).
- Four eval cases that start from the text of a prompt.

### Changed

- The Docker Compose stack serves Base next to Ethereum mainnet by default.
- A route sends about a third of the previous requests to the RPC node: web3 no longer asks for
  `eth_chainId` twice before every `eth_call`.
- `pool_tokens` has an index by token, so pools are found faster in a large database (migration 007).

## [0.2.0] - 2026-12-25

The quotes become available to language models: an MCP server, a console assistant on top of it, evals
that measure the assistant, and a defence against fake tokens and prompt injection.

### Added

- **MCP server** `pool-prices-mcp` with four read-only tools: `list_chains`, `find_tokens`,
  `get_quote` and `get_route`. Amounts can be given in whole tokens.
- **Token trust.** `python -m pool_prices.token_lists sync` loads the lists of `TOKEN_LISTS`. The
  `token_trust` view marks tokens as listed, unlisted or suspicious, and quotes carry `warnings`.
- **Console assistant** `pool-prices-assistant` on the Claude API: the tools of the MCP server, prompt
  cache, cost of every question, limits of steps, time and money, retries, and a restart of a dead
  server. The default model is Claude Haiku 5.5.
- **Evals** (`make eval`): 40 ordinary questions and 20 attacks in a frozen environment, checks by
  code, an LLM judge with a rubric, its calibration (`make calibrate`) and a saved baseline.
- **Security.** Token names are cleaned in the database. After every answer code adds a warning that
  the model left out and flags addresses that no tool returned.
- Fields in whole tokens and `rate` in quotes and routes.
- Seed data for Ethereum mainnet (`sql/seeds/1.sql`).
- Documentation by topic in `docs/`, and a script that records the demo (`make demo`).

### Changed

- Two-hop routes use only listed intermediate tokens.

### Upgrading from 0.1.0

Run `python -m pool_prices.migrate`, then set `TOKEN_LISTS` and run
`python -m pool_prices.token_lists sync` before starting the service. Until the sync, two-hop routes
through tokens that are not listed disappear.

## [0.1.0] - 2026-12-07

First release.

### Added

- Quotes for Uniswap V2 (and forks), Uniswap V3 and Uniswap V4 pools, ranked by output amount.
- Two-hop routes through intermediate tokens, flagged per chain with `tokens.is_intermediate`.
- Several EVM chains in one service, configured with a `CHAINS` JSON array. Each request uses
  the RPC client, Multicall3 address and timeout of its own chain.
- Startup check that every RPC reports the configured chain id; the service refuses to start
  on a mismatch and keeps serving the other chains when one RPC is unreachable.
- Block pinning: all reads of one quote or route use the same block.
- HTTP API: `/v1/quote`, `/v1/route`, `/v1/chains`, `/health`, `/ready`, `/metrics`,
  with OpenAPI docs at `/docs`.
- Readiness per chain: `503` only when the database or every chain is down.
- Result cache with single-flight, and a TTL cache for intermediate tokens.
- Prometheus metrics with a bounded `chain` label for HTTP and RPC requests.
- JSON logs with request ids. Errors are logged by type and HTTP status only, so RPC URLs
  with API keys never reach the logs.
- PostgreSQL schema where a pool, its DEX and its tokens must belong to the same chain, and
  addresses are stored lowercase.
- Migration runner: `python -m pool_prices.migrate` (`init`, `upgrade`, `status`, `mark`).
- Seed data for Base (`sql/seeds/8453.sql`).
- Docker image with pinned base images and a health check; Docker Compose stack with
  PostgreSQL and migrations.
- CI on GitHub Actions (ruff, mypy, tests with a 95% coverage gate, Docker smoke test),
  pre-commit hooks and Dependabot.

[Unreleased]: https://github.com/MrBeliaev/pool-prices/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/MrBeliaev/pool-prices/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/MrBeliaev/pool-prices/releases/tag/v0.1.0
