# Agentic Ledger + LiteLLM

LiteLLM plays either role:

## LiteLLM as your gateway (ledger in front)

```bash
AGENTICLEDGER_UPSTREAM_URL=http://127.0.0.1:4000 agenticledger start
```

Point OpenAI clients at `http://127.0.0.1:8000/v1` using your gateway key
and model name. Calls are recorded whether or not the
client's address ends in `/v1`, and also under LiteLLM's other addresses for
the same calls: `/engines/<model>/chat/completions`, `/completions`,
`/openai/...` and `/anthropic/...`.

LiteLLM also serves routes the ledger does not record: embeddings, images,
audio, batches, `/interactions`, Gemini-format `generateContent`, and
`/vertex_ai/...`. A call sent to the ledger on one of those is passed to
LiteLLM without a record, and budgets, rate limits and lists do not apply to
it. Stop all calls does: while it is on, no POST is passed on. LiteLLM also
accepts a model named in the address (`?model=`), which the ledger's lists do
not see. To hold a client to certain models, restrict them on the LiteLLM
side as well.

The ledger records [supported requests](../../README.md#how-it-works)
sent through this proxy. Costs depend on the usage data LiteLLM
forwards and the configured model prices.

Nothing has to change on the LiteLLM side:

- **Streamed calls.** A streamed chat completion reports token counts only
  when the request asks for them. When your client does not say either way,
  the ledger asks (`stream_options.include_usage`) and keeps the extra usage
  event out of your client's stream. The routes tested (`openai/` and
  `ollama_chat/`) accept it. A route that refuses it (the `oci/` provider
  does) fails the streamed call, and the call's record says so. Then either
  set `AGENTICLEDGER_STREAM_USAGE=off` in the ledger, or turn on LiteLLM's
  `drop_params` for that route. If your clients already read a usage event that the gateway
  sends by itself, set `AGENTICLEDGER_STREAM_USAGE=keep`. To send every
  request exactly as written, set `AGENTICLEDGER_STREAM_USAGE=off`. See
  [streamed calls and usage](../pricing.md#streamed-calls-and-usage).
- **Model names.** A provider prefix such as `openai/gpt-4o` or
  `anthropic/claude-sonnet-4-6` takes the listed price. A name of your own
  that only extends a listed one, such as `gpt-4o-prod`, is recorded as
  unpriced rather than given the `gpt-4o` price. Give it a rate with
  `AGENTICLEDGER_PRICING`. See
  [how matching works](../pricing.md#how-matching-works).
- **Calls with no usage.** If a call comes back without token counts and a
  budget or run ceiling applies, the ledger counts its own estimate and
  labels it as an estimate. See
  [when no usage comes back](../pricing.md#when-no-usage-comes-back).

- **Slow reasoning models.** The ledger waits 600 seconds while LiteLLM
  sends nothing, then fails the call with HTTP 502. A call that is not
  streamed sends nothing until the whole answer is ready, so a model that
  thinks for longer needs a higher limit: set
  `AGENTICLEDGER_UPSTREAM_TIMEOUT` (seconds) or `[proxy] upstream_timeout`,
  and restart. LiteLLM has its own request timeout as well; the shorter
  of the two wins.

## LiteLLM as a library

```python
import litellm
litellm.api_base = "http://localhost:8000/v1"
```

Either way the ledger's budgets and loop guards sit in the request path.
