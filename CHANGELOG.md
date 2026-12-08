# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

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

[Unreleased]: https://github.com/MrBeliaev/pool-prices/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/MrBeliaev/pool-prices/releases/tag/v0.1.0
