# Agentic Ledger + LiteLLM

LiteLLM plays either role:

## LiteLLM as your gateway (ledger in front)

```bash
AGENTICLEDGER_HOST=127.0.0.1 AGENTICLEDGER_UPSTREAM_URL=http://127.0.0.1:4000 agenticledger start
```

Point OpenAI clients at `http://127.0.0.1:8000/v1` using your gateway key
and model name. The ledger records [supported requests](../../README.md#how-it-works)
sent through this proxy. Costs depend on the usage data LiteLLM
forwards and the configured model prices.

Nothing has to change on the LiteLLM side:

- **Streamed calls.** A streamed chat completion reports token counts only
  when the request asks for them. When your client does not say either way,
  the ledger asks (`stream_options.include_usage`) and keeps the extra usage
  event out of your client's stream. If the gateway turns that request down,
  the ledger sends your client's own request once and stops asking until it
  restarts. If your clients already read a usage event that the gateway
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

## LiteLLM as a library

```python
import litellm
litellm.api_base = "http://localhost:8000/v1"
```

Either way the ledger's budgets and loop guards sit in the request path.
