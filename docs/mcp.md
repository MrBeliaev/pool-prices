# MCP server

`pool-prices-mcp` exposes the quote service to Claude and other
[Model Context Protocol](https://modelcontextprotocol.io) clients over stdio. It uses the
same settings, database and RPC clients as the HTTP API, and needs no HTTP server running.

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

## Trying the tools in the MCP Inspector

```bash
uv run mcp dev src/pool_prices/mcp_server.py
```

This starts the [MCP Inspector](https://github.com/modelcontextprotocol/inspector) in the
browser. It needs the dev dependencies (`uv sync`) and Node.js, because the Inspector is
fetched with `npx`. Run it from the project directory, so the local dotenv file with
`DATABASE_URL` and `CHAINS` is picked up. In the Inspector, connect, open **Tools**, list
them and call `list_chains`, then `find_tokens` with `weth` and `usdc`, then `get_route` with
the two addresses and `amount_in_decimals` set to `1`.

`mcp dev` imports `mcp_server.py` by its file path, under a module name that is missing
from `sys.modules`. A parametrized pydantic generic evaluated at import time, such as
`Context[Runtime, Any]`, then fails with `KeyError: 'server_module'`. Tool parameters
therefore use the `ToolContext` alias, which is parametrized for mypy only; keep using it in
new tools. A test loads the file the same way and fails if this breaks.
