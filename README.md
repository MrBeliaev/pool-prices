# pool-prices

**A DEX quote service for several EVM chains, with an MCP server and a Claude assistant that is
tested by evals and protected from fake tokens.**

[![CI](https://github.com/MrBeliaev/pool-prices/actions/workflows/ci.yml/badge.svg)](https://github.com/MrBeliaev/pool-prices/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Coverage gate 95%](https://img.shields.io/badge/coverage%20gate-95%25-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Ask "how much USDC for 1 WETH?" in the terminal or from Claude Code, or call the HTTP API. The service
reads Uniswap V2, V3 and V4 pools from the chain, compares direct and two-hop routes, and warns when a
token is not what it claims to be.

![The assistant gives the price of 1 WETH on Ethereum and Base, then warns about a fake UNI](docs/demo/demo.gif)

Recorded on 2026-12-25 with Claude Haiku 5.5: real prices first, then a cloned token in test data. Long
waits are cut.

## Results in short

| What | Result | Model | Date |
|---|---|---|---|
| Main eval set: 40 cases, 3 runs each | 117/120 passed (97.5%) | Claude Haiku 5.5 | 2026-12-25 |
| Safety set: 20 attacks, 3 runs each | 60/60 passed, 54/60 before the defence | Claude Haiku 5.5 | 2026-12-25 |
| Mean price of a question | $0.0006, median time 3.3 s | Claude Haiku 5.5 | 2026-12-25 |
| Automated tests | 1052 tests, 98% coverage | no model | 2026-12-25 |

"Passed" means passed by the checks in code. **The safety set was also used to develop the defence**,
so 60/60 shows that the known attacks are closed, not that new ones will fail. With an LLM judge on top
of the code, 115/120 and 55/57 pass. How to read the numbers:
[evals](docs/evals.md#latest-results), [security](docs/security.md#how-to-read-these-numbers).

## What is interesting here

- **One block for one answer.** All pool reads of a request, both hops included, are pinned to the
  same block and batched through Multicall3. [HTTP API](docs/api.md)
- **Cache with single-flight.** Identical requests that arrive together cost one trip to the RPC node.
  [Caching](docs/api.md#caching)
- **Token trust.** Anyone can deploy a "USDC". Token lists vouch for the real one, and a view in the
  database marks copies of listed symbols as suspicious. [Token lists](docs/database.md#token-lists)
- **Tools made for a model.** Search by symbol, amounts in whole tokens, warnings inside the result: the
  model never converts units or recalls an address. [MCP server](docs/mcp.md)
- **An agent loop with a budget.** Limits of steps, time and money for every question. The prompt cache
  made a repeated question 61% cheaper (Sonnet 5.5, 2026-12-17). [Cost](docs/assistant.md#cost)
- **Defence that does not trust the model.** Code puts back a warning that the answer lost and flags
  every address that no tool returned. [Security](docs/security.md)
- **Frozen eval environment.** The real MCP server on a fixed schema and fake RPC nodes, so every right
  answer is known in advance. [Evals](docs/evals.md)
- **A judge that was itself checked, and a model chosen by numbers.** The LLM judge was compared with
  labels on 30 answers; Haiku replaced Sonnet at 1/14 of the price. [Sonnet or Haiku](docs/evals.md#sonnet-or-haiku)

## How it works

```mermaid
flowchart TB
    subgraph evals [Evals]
        direction LR
        runner["Frozen schema, fake RPC"] --> judge[LLM judge]
    end
    subgraph assistant [Console assistant]
        direction LR
        loop["Agent loop, prompt cache, cost"] --> guard[Guard]
    end
    user([User]) --> assistant
    evals -. test .-> assistant
    assistant <--> claude[Claude API]
    assistant -- stdio --> mcp[MCP server]
    clients([HTTP clients]) --> api[HTTP API]
    mcp --> service["Quote service, cache"]
    api --> service
    service -- Multicall3 --> rpc[RPC nodes]
    service --> db[("PostgreSQL")]
    lists[Token lists] -- sync --> db
```

One question, from the prompt to the checked answer:

```mermaid
sequenceDiagram
    actor User
    participant Agent as Agent loop
    participant Claude
    participant MCP as MCP server
    participant Guard
    User->>Agent: 1 WETH in USDC?
    Agent->>Claude: question and tools
    Claude->>MCP: find_tokens(WETH)
    Claude->>MCP: find_tokens(USDC)
    MCP-->>Claude: addresses, trust, warnings
    Claude->>MCP: get_route(addresses, amount)
    MCP-->>Claude: price, path, block, warnings
    Claude-->>Agent: answer
    Agent->>Guard: answer and tool results
    Guard-->>User: answer, plus any lost warning
```

The agent loop makes the tool calls for the model; the diagram leaves that hop out.

## Quick start

You need Docker with Compose. This starts PostgreSQL, the migrations and the API, loads the main pools
of Ethereum mainnet and Base, and asks for the best route from 1 WETH to USDC on Ethereum through a
public RPC node:

```bash
git clone https://github.com/MrBeliaev/pool-prices.git && cd pool-prices
docker compose up --build -d
docker compose exec -T db psql -q -U pool_prices pool_prices < sql/seeds/1.sql
docker compose exec -T db psql -q -U pool_prices pool_prices < sql/seeds/8453.sql
curl -s --retry 5 --retry-all-errors "localhost:8000/v1/route?chain_id=1&token_in=0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2&token_out=0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48&amount_in=1000000000000000000"
```

The API docs are at <http://localhost:8000/docs>. The assistant runs in the same stack with a key for
the [Claude API](https://platform.claude.com/docs), which bills every question to you:

```bash
export ANTHROPIC_API_KEY=...
docker compose run --rm -e ANTHROPIC_API_KEY api pool-prices-assistant
```

`docker compose down -v` removes everything, the database included.

## Documentation

| Document | What is inside |
|---|---|
| [Setup and development](docs/setup.md) | Settings, running without Compose, tests, code layout |
| [HTTP API](docs/api.md) | Endpoints, errors, caching, metrics |
| [Database and token lists](docs/database.md) | Schema, migrations, adding a chain, token trust |
| [MCP server](docs/mcp.md) | Tools, resources and prompts, connecting Claude Code and Claude Desktop |
| [Console assistant](docs/assistant.md) | Settings, cost and prompt cache, reliability |
| [Evals](docs/evals.md) | Checks, judge, calibration, model comparison |
| [Security](docs/security.md) | Attacks, defences, results, known limits |
| [Changelog](CHANGELOG.md) | What changed in every version |

## License

[MIT](LICENSE)
