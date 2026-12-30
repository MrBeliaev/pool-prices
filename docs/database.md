# Database and token lists

The schema lives in [`sql/schema.sql`](../sql/schema.sql); changes for existing databases live
in [`sql/migrations/`](../sql/migrations). Make every schema change in both places; a test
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

## Data model

| Table | Content |
|---|---|
| `chains` | `chain_id`, name and `type`: `evm`, `solana`, `tron`, `ton`, `sui`, `aptos`, `starknet`, `near` or `cosmos` |
| `dexes` | One row per DEX deployment: `protocol` (`uniswap_v2`, `uniswap_v3`, `uniswap_v4`), `chain_id`, factory, quoter, default fee (V2) |
| `tokens` | `chain_id`, address, symbol, name, decimals, `is_intermediate`, `is_wrapped_native`, and the trust data: `listed_by`, `added_by`, `symbol_raw`, `name_raw` |
| `listed_tokens` | Entries of the synced token lists: `chain_id`, address, `source`, symbol, decimals, name |
| `pools` | Pool address (V4: 32-byte pool id), DEX, fee, V4 `tick_spacing` and `hooks` |
| `pool_tokens` | Tokens of each pool, in pool order |

Rules enforced by the database:

- A pool's DEX and all its tokens are on the same chain (composite foreign keys).
  `chain_id` of `pools` and `pool_tokens` is filled automatically when omitted.
- Addresses are stored lowercase.
- A chain has at most one wrapped native token.
- Token symbols keep only `A-Z a-z 0-9 . + _ $ -`, at most 20 characters. `symbol_raw` keeps
  the original.
- Token names are free text of their creators, so they are cleaned: no tags, control or invisible
  characters, quotes, braces, links or addresses, at most 64 characters. `name_raw` keeps the
  original. Names in `listed_tokens` are cleaned in the same way, without a copy.
- A V2 DEX has a default fee, other protocols set the fee per pool.
- V4 pools have `tick_spacing` and `hooks`, other pools have neither.

The service quotes only on `evm` chains. The other types are reserved: those chains have no EVM chain id,
their addresses can be case-sensitive, and their DEXes need clients of their own. The table only describes
chains; `CHAINS` decides which of them are served. A chain that is missing from the table works and is shown
as `chain <id>`.

## Adding a chain

1. Write a seed file `sql/seeds/<chain_id>.sql` with the chain itself, its DEXes, tokens, pools and
   pool tokens; use [`sql/seeds/8453.sql`](../sql/seeds/8453.sql) (Base) as an example.
   Take factory and quoter addresses from the official deployment docs of each DEX,
   lowercase. Seeds are idempotent, so they can be re-applied.
2. Apply it: `psql "$DATABASE_URL" -f sql/seeds/<chain_id>.sql`.
3. Add the chain to `CHAINS` and restart the service.

## Intermediate tokens

Two-hop routes go through tokens flagged as intermediate on the requested chain:

```sql
UPDATE tokens SET is_intermediate = true WHERE chain_id = 8453 AND address = '0x...';
```

Only listed tokens are used: a flagged token with an empty `listed_by` is ignored.

The service picks the change up within `INTERMEDIATES_TTL` seconds, without a restart.

## Wrapped native token

`is_wrapped_native` marks the token that wraps the native coin of the chain, such as WETH on Ethereum and
Base. The seeds set it; the MCP server shows it in the [list of chains](mcp.md#resources). As with
intermediate tokens, a flagged token with an empty `listed_by` is ignored.

## Token lists

Anyone can deploy a token called USDC, so the database records which lists vouch for each
token in `listed_by`. The lists are stored in `listed_tokens`, apart from `tokens`: a sync never
adds tokens. When a token is inserted into `tokens`, the database looks its address up in
`listed_tokens` and fills in `listed_by` and a missing name. An entry counts only when its
decimals match the token's.

The lists use the [Token Lists](https://tokenlists.org) format and are configured in
`TOKEN_LISTS`, with `https` URLs only:

```bash
TOKEN_LISTS=[{"source": "uniswap", "url": "https://tokens.uniswap.org"}]
```

```bash
python -m pool_prices.token_lists sync
```

The sync needs no RPC calls. It runs on demand, so schedule it (for example with cron) to keep
the lists fresh. For every chain in `CHAINS` it:

- replaces the entries of each list in `listed_tokens`;
- updates `listed_by` of the tokens already in the database and fills in missing names;
- leaves a chain unchanged when the list has shrunk by more than half since the last sync;
- drops lists that are no longer configured and chains that are no longer served. `manual` is
  reserved for tokens listed by hand, as in the seeds, and is never dropped.

The `token_trust` view derives the trust of a token:

| Trust | Meaning |
|---|---|
| listed | At least one list contains the token |
| unlisted | No list contains it |
| suspicious | Unlisted, and its symbol copies a token listed on the same chain (even one missing from `tokens`) or had characters removed |

When upgrading a database from before migration `004`, run the sync before starting the
service: intermediate tokens must be listed, so two-hop routes disappear until then.
