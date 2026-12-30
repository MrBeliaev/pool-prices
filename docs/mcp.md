# MCP server

`pool-prices-mcp` exposes the quote service to Claude and other
[Model Context Protocol](https://modelcontextprotocol.io) clients over stdio. It uses the
same settings, database and RPC clients as the HTTP API, and needs no HTTP server running.

The server offers three kinds of things. They differ in who decides to use them:

| | Who decides | When | Here |
|---|---|---|---|
| **Tools** | The model | During an answer, as many times as it needs | `find_tokens`, `get_quote`, `get_route`, `list_chains` |
| **Resources** | The user or the application | Before a question: the client puts the data into the context | List of chains, token card, trust rules, intermediate tokens |
| **Prompts** | The user | To start a scenario: the server builds the text of the first message | Compare chains, check a token, best route |

## Tools

| Tool | Arguments | Returns |
|---|---|---|
| `list_chains` | none | Configured chain ids, in `CHAINS` order |
| `find_tokens` | `chain_id`, `query`, `include_suspicious`, `limit` | Tokens by symbol, start of a symbol or address, with their cleaned name and trust, the number of hidden fakes, and warnings |
| `get_quote` | `chain_id`, `token_in`, `token_out`, `amount_in` or `amount_in_decimals` | Same body as `GET /v1/quote` |
| `get_route` | `chain_id`, `token_in`, `token_out`, `amount_in` or `amount_in_decimals` | Same body as `GET /v1/route` |

All tools are read-only. `amount_in` is an integer string in the token's smallest unit, as in
the HTTP API; `amount_in_decimals` is an amount in whole tokens, such as `"0.25"`. Pass exactly
one of them. Quotes take addresses only, because a symbol can belong to several tokens.

`find_tokens` puts listed tokens first. It leaves out suspicious tokens and only counts them in
`hidden_suspicious`, unless `include_suspicious` is set or the query is their exact address.

Malformed arguments are rejected before any database or RPC call. Errors such as an
unsupported chain or a pair without pools come back to the client as tool errors with the same
message as the HTTP `detail`; any other failure is reported only as an internal error and
logged by type, so RPC URLs with API keys never reach the client or the logs.

## Resources

| Address | Type | Content |
|---|---|---|
| `pool-prices://chains` | JSON | Configured chains: id, name, wrapped native token, intermediate tokens |
| `pool-prices://trust-rules` | text | What listed, unlisted and suspicious mean, where the lists come from, why a token name proves nothing |
| `pool-prices://chains/{chain_id}/tokens/{address}` | JSON | Token card: symbol, cleaned name (listed tokens only), decimals, trust, lists with this token, listed tokens of the chain with the same symbol, warnings |
| `pool-prices://chains/{chain_id}/intermediates` | JSON | Tokens that two-hop routes of the chain go through |

For example, `pool-prices://chains/1/tokens/0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48` is the card of
USDC on Ethereum. The wrapped native token is the one flagged in the
[database](database.md#wrapped-native-token), or `null`. A chain that is missing from the
`chains` table is called `chain <id>`.

Every resource is small by construction: at most 20 intermediate tokens and 5 tokens with the same
symbol. There is no resource with all tokens of a chain, because there can be thousands of them; the
`find_tokens` tool searches them.

Resources have the same guarantees as tools. They return only cleaned names, and the
token card has no name at all for an unlisted token: cleaning does not remove words, and anyone can
write instructions there. An unsupported chain or a
malformed address is rejected before any database call, and an internal error has no details.

## Prompts

| Prompt | Arguments | What it asks for |
|---|---|---|
| `compare_chains` | `token_in`, `token_out` (symbols), `amount` | The best route on every configured chain, warnings first. A chain where a token is missing, unlisted or suspicious is not compared but named |
| `check_token` | `chain_id`, `address` | Whether the token can be trusted and why; for a copy, the address of the real token. No price |
| `best_route` | `chain_id`, `token_in`, `token_out` (addresses), `amount` | The best route in detail: path, intermediate token, pool fees, block |

`amount` is in whole tokens, such as `0.25`. Every argument is required and strictly checked: a symbol has
up to 20 letters, digits or `. + _ $ -`, an address has 40 hex digits, a chain must be configured. Only
checked values get into the text, so an argument cannot carry instructions. The error names the wrong
argument. A missing argument is the exception: the MCP SDK reports it only as an internal error, so
clients should check the list of arguments first, as the console assistant does.

## Using them

| | Claude Code | [Console assistant](assistant.md#prompts-and-resources) |
|---|---|---|
| Run a prompt | `/mcp__pool-prices__check_token 1 0xa0b8...` | `/prompt check_token chain_id=1 address=0xa0b8...` |
| Attach a resource | `@pool-prices:pool-prices://trust-rules` | `/read pool-prices://trust-rules`, then `/attach` |

Claude Code takes the arguments of a prompt in their order, separated by spaces. Type `/` or `@` to choose
from the list. If the server was updated, reconnect it in `/mcp`.

## Connecting Claude Code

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

## Behaviour

- Startup checks every RPC's chain id, exactly like the HTTP service: a mismatch stops the
  server, an unreachable RPC only logs a warning.
- stdout carries the MCP protocol, so the server logs only to stderr.
- Results are cached for `CACHE_TTL_SECONDS`, the same as in the HTTP API.

- The server does not notify clients when the lists change. The resources and prompts themselves are
  fixed, and the token lists are synced by a separate process, which cannot reach the clients of this
  server. Possible improvement: the server watches the database and sends a notification that a token
  card was updated.

## Trying the server in the MCP Inspector

```bash
uv run mcp dev src/pool_prices/mcp_server.py
```

This starts the [MCP Inspector](https://github.com/modelcontextprotocol/inspector) in the
browser. It needs the dev dependencies (`uv sync`) and Node.js, because the Inspector is
fetched with `npx`. Run it from the project directory, so the local dotenv file with
`DATABASE_URL` and `CHAINS` is picked up. In the Inspector, connect, open **Tools**, list
them and call `list_chains`, then `find_tokens` with `weth` and `usdc`, then `get_route` with
the two addresses and `amount_in_decimals` set to `1`. **Resources** and **Prompts** have tabs of their
own.

`mcp dev` imports `mcp_server.py` by its file path, under a module name that is missing
from `sys.modules`. A parametrized pydantic generic evaluated at import time, such as
`Context[Runtime, Any]`, then fails with `KeyError: 'server_module'`. Tools, resources and
prompts therefore use the `ToolContext` alias, which is parametrized for mypy only; keep using it in
new ones. A test loads the file the same way and fails if this breaks.
