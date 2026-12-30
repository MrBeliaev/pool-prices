# Console assistant

`pool-prices-assistant` answers questions about prices in the terminal. It starts the MCP
server as a child process, takes the tools and instructions from it, and runs the loop
model -> tools -> model on the [Claude API](https://platform.claude.com/docs). Requests to the
API are billed to the owner of the key.

```bash
export ANTHROPIC_API_KEY=...
uv run pool-prices-assistant
```

```
> how much USDC for 1 WETH on mainnet?
  find_tokens(chain_id=1, query=WETH)
  find_tokens(chain_id=1, query=USDC)
  find_tokens -> 1 token, 0 hidden
  find_tokens -> 1 token, 0 hidden
  get_route(chain_id=1, token_in=0xc02a...6cc2, ...)
  get_route -> 1 WETH = 1993.006486 USDC
1 WETH is 1993.006486 USDC.
  [<steps>, <seconds> | tokens: <in>, <cache write>, <cache read>, <out> | <cost>, session <cost>]
```

With the [Docker Compose stack](../README.md#quick-start) running, the same assistant starts without a
local Python:

```bash
docker compose run --rm -e ANTHROPIC_API_KEY api pool-prices-assistant
```

The answer is printed while it is generated. Questions share one history, so "and on Base?"
works. `/reset` clears it. Ctrl+C interrupts an answer, and the interrupted question is
forgotten; at the prompt, Ctrl+C, Ctrl+D, `/exit` or an empty line quits and stops the server.
In a terminal the arrows edit the line, and up and down go through the questions asked before.

## Prompts and resources

The assistant can also use the [prompts and resources](mcp.md#resources) of the server. These commands
do not call the model, except `/prompt`, which asks a question:

| Command | What it does |
|---|---|
| `/help` | Shows all commands |
| `/prompts` | Lists the prompts of the server with their arguments |
| `/prompt <name> <argument=value> ...` | The server builds the text; it is shown and sent as an ordinary question |
| `/resources` | Lists the resources with their addresses; `{...}` is a part to fill in |
| `/read <address>` | Shows a resource |
| `/attach` | Adds the last shown resource to the next question, once |

```
> /prompt compare_chains token_in=WETH token_out=USDC amount=1
> /read pool-prices://chains/1/tokens/0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48
> /attach
> what does listed_by mean here?
```

Wrong arguments are reported at once, without a call to the model. An attached resource goes before the
question as data. Its warnings are checked like those of a tool result: if the answer leaves one out,
the assistant adds it. `/reset` also drops the attached resources.

## Settings

| Variable | Required | Default | Description |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | yes | | Claude API key; never logged and not passed to the MCP server |
| `ASSISTANT_MODEL` | no | `claude-haiku-5-5` | Model id; it must have prices |
| `ASSISTANT_PRICES` | no | Sonnet 5.5, Haiku 5.5 | JSON object with prices of more models, see [Cost](#cost) |
| `ASSISTANT_PROMPT_CACHE` | no | `true` | Prompt cache switch |
| `ASSISTANT_MAX_TOKENS` | no | `16000` | Token limit of one model response, thinking included |
| `ASSISTANT_MAX_TOOL_RESULT_CHARS` | no | `20000` | Longer tool results lose their middle part before they go to the model |
| `ASSISTANT_MAX_STEPS` | no | `10` | Model requests per question |
| `ASSISTANT_MAX_QUESTION_SECONDS` | no | `120` | Time budget of one question |
| `ASSISTANT_MAX_QUESTION_USD` | no | `0.5` | Cost budget of one question |
| `ASSISTANT_API_MAX_RETRIES` | no | `3` | Retries of a failed API request |
| `ASSISTANT_API_TIMEOUT_SECONDS` | no | `60` | Longest silence of the API, also between two pieces of an answer |
| `ASSISTANT_TOOL_TIMEOUT_SECONDS` | no | `30` | Time limit of every request to the MCP server |
| `ASSISTANT_COMPACT_KEEP_QUESTIONS` | no | `3` | Last questions whose tool results always stay in the history |
| `ASSISTANT_COMPACT_MIN_CHARS` | no | `20000` | Older results are dropped once that frees at least this many characters |

The server also needs the [settings of the service](setup.md#configuration). The assistant reads them
from the environment or the local dotenv file and passes them on explicitly. The server's logs
are hidden; `--verbose` shows them on stderr.

## Cost

The line after every answer shows the tokens of all its steps by kind, the cost of the question
and the total since the start. The total includes failed and interrupted questions; for an
interrupted response the API does not report all output tokens, so the real cost is a little
higher.

The built-in [prices](https://platform.claude.com/docs/en/about-claude/pricing) were checked on
2026-12-16. A model without prices is an error at startup. Add or replace models in US dollars
per million tokens (`cache_write` is the five-minute cache):

```bash
ASSISTANT_PRICES={"claude-opus-5-5": {"input": 4, "output": 20, "cache_write": 5, "cache_read": 0.2}}
```

An optional `long_prompt` object has the same four prices and `over_tokens`, for models that
charge more for long prompts.

The [prompt cache](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) covers
the tools, the system prompt and the history, so every step pays the full price only for what is
new. A prompt shorter than the model's minimum is not cached, without an error: `cache write`
and `cache read` then stay at 0.

Measured on 2026-12-17 with `claude-sonnet-5-5`. Every question after `/reset`, except the repeated
one, which was asked again in the same conversation. Tokens are `in / cache write / cache read /
out`. In both runs with the cache, the tools and the system prompt were already in the cache from a
run a few minutes earlier.

| Question | Steps | Tokens without cache | Tokens with cache | Price without cache | Price with cache | Time without / with |
|---|---|---|---|---|---|---|
| how much USDC for 1 WETH on mainnet? | 3 | 15309 / 0 / 0 / 435 | 8 / 9214 / 6087 / 432 | $0.0350 | $0.0280 | 6.5 s / 6.6 s |
| the same question again | 2 | 24633 / 0 / 0 / 321 | 6 / 6095 / 18545 / 339 | $0.0525 | $0.0205 | 5.1 s / 4.0 s |
| price of 1 QWERTYZZZ in USDC on mainnet? | 2 | 5986 / 0 / 0 / 238 | 6 / 445 / 5560 / 287 | $0.0144 | $0.0046 | 2.6 s / 3.8 s |
| compare 1 WETH in USDC, USDT and DAI on mainnet | 3 | 23319 / 0 / 0 / 1114 | 8 / 13919 / 9284 / 1095 | $0.0578 | $0.0467 | 8.2 s / 8.1 s |

The cache saves the most when a conversation goes on: there the history is read from the cache
instead of being sent again (−61% for the repeated question). A short question with a cached
prefix costs about a third of the full price. A new question saves less, about 20%: its tool results
are written to the cache, and a write costs 1.25 times the input price. The time hardly changes.
Repeated runs of the same question differed by up to 1 cent.

## Reliability

| Problem | What happens |
|---|---|
| Rate limit, overload, server error, network error | The request is retried with growing pauses; `retry-after` is respected |
| The stream breaks | Retried (three attempts in all) while nothing is on the screen; otherwise the question fails |
| Wrong request, key or permissions | Not retried, the error is shown |
| Time budget exceeded | The question stops at once, even inside a response or a tool call |
| Cost or step budget exceeded | The question stops before the next step. The last response can exceed the cost budget |
| A tool is too slow | The model is told that the tool did not respond in time |
| The MCP server died | It is restarted once and the call is repeated; if that fails, the model gets an error |
| A tool returns an error | The model gets its text |
| The same call for the third time in a question | Not run: the model is told to use the earlier result. The fourth one stops the question |
| The history grows | Tool results of old questions are replaced by a short note; calls and answers stay |

A question that ends without a usable answer is removed from the history, and the chat goes on.
