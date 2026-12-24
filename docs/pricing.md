# Model pricing: how to add or correct a model

Prices live in plain JSON files, one per provider, in
[`agenticledger/pricing_data/`](../agenticledger/pricing_data/). Updating
them needs no Python: edit one file, run the tests, open a PR. This is a
great first contribution, and it genuinely matters: every model priced is
a user whose budgets and reports work.

## Reading a recorded price

New calls store `pricing_evidence` alongside `cost_usd`. The evidence identifies
the effective billing model, matched pattern, rate source, USD per million
tokens, counting convention and observed usage. A provider's explicit charge
takes precedence, including zero. Missing usage and unknown rates leave the
cost null. Repricing fills in missing costs and their evidence together.
Earlier calls can have no evidence.

Two counters describe portions of existing totals. [OpenAI reasoning
tokens](https://developers.openai.com/api/docs/guides/reasoning) are already
in `tokens_out`. [Claude cache writes](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
and [Bedrock cache writes](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_TokenUsage.html)
include `cache_write_1h_tokens` within `cache_write_tokens`. Claude's default
write rates are 1.25× input for five minutes and 2× for one hour. An explicit
write-rate override applies to both. The cache audit separates the gross read
discount from net savings after writes.

On December 15, 2026 we checked [Claude text and cache rates](https://platform.claude.com/docs/en/about-claude/pricing)
including Sonnet 5, [Google text and cached input rates](https://cloud.google.com/model-garden/pricing)
for Gemini 2.5, and [Jev](https://openrouter.ai/typesafe). The `gemini-2.5-pro` row carries the `gemini-3.8-flash` rate, because Google serves and bills requests to it as that model (see the limits below). Apply custom rates if your deployment is billed differently. Gateway model IDs
and regional deployments can have different billing.

The same check covered standard cached-input rates for GPT-4.1,
GPT-5, o3 and o4-mini plus the [o1-mini rates](https://developers.openai.com/api/docs/models/o1-mini),
using [OpenAI pricing](https://developers.openai.com/api/docs/pricing) and
individual model cards. Other pack entries retain their earlier verification
dates. Recorded costs can differ from regional, negotiated, batch, long-context
or gateway charges. A provider may omit usage on an interrupted stream.

## Gateway pricing and streaming

The model determines cache rates. For example, Claude behind an OpenAI-compatible
gateway uses [Claude cache rates](https://platform.claude.com/docs/en/about-claude/pricing).
The response format determines how to count the tokens. OpenAI prompt totals
include cached input, while native Claude reports those tokens separately.

The OpenAI pack prices [GPT-5 Pro](https://developers.openai.com/api/docs/models/gpt-5-pro),
[5.2 Pro](https://developers.openai.com/api/docs/models/gpt-5.2-pro),
[5.4 Pro](https://developers.openai.com/api/docs/models/gpt-5.4-pro),
[5.5 Pro](https://developers.openai.com/api/docs/models/gpt-5.5-pro),
[o1 Pro](https://developers.openai.com/api/docs/models/o1-pro) and
[o3 Pro](https://developers.openai.com/api/docs/models/o3-pro) individually.
On December 22, 2026 we added GPT-5.5, GPT-5.1, GPT-5 Codex, GPT-5.1 Codex Max,
GPT-5.3 Codex, `gpt-5-chat-latest`, o3 and o4-mini deep research, Claude
Opus 5.6, Sonnet 5.6, Opus 4.1 and Sonnet 4.6 from the same OpenAI and Claude
pages, then GPT-5.1 Codex, GPT-5.1 Codex Mini, GPT-5.2 Codex,
`gpt-5.1-chat-latest`, `gpt-5.2-chat-latest` and the `claude-opus-4-0` and
`claude-sonnet-4-0` aliases. A name that only extends a listed model no longer borrows its price
(see [How matching works](#how-matching-works)).
Existing priced calls keep their recorded amounts.

### Streamed calls and usage

A streamed Chat Completions call reports its token counts only when the
request asks for them with
[`stream_options.include_usage`](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).

- If the client does not say either way, the ledger asks. The extra usage
  event (an empty `choices` list plus `usage`) is recorded and kept out of
  the stream the client receives. The provider may also add `"usage": null`
  to the other events. Those pass through as received.
- If the client sets `include_usage` itself, to `true` or `false`, the
  request goes out exactly as sent and the stream comes back untouched.
- If a server refuses the option, the call fails with that server's own
  answer. The ledger does not send the request a second time and does not
  change how later calls are sent. When the server's answer names the
  option, the record of the call says so. Set
  `AGENTICLEDGER_STREAM_USAGE=off` there. Off applies to every server the
  ledger talks to, so the other routes behind the same gateway stop being
  asked as well.
- The ledger shows the token counts the server reports. If a server does not
  report them for streamed calls, because it ignores the option or because
  the option is off, tokens and cost stay empty for those calls. Non-streamed
  calls on the same server still carry their counts.
- Tested on December 23, 2026 with Ollama 0.40.22, LiteLLM 1.115.0 and the
  Portkey gateway 1.15.2, each with a local model behind it: Ollama,
  LiteLLM's `openai/` and `ollama_chat/` routes and Portkey's `openai`
  provider route accept the option and report exact counts. LiteLLM's
  Oracle Cloud (`oci/`) route refuses it by name. Portkey's `ollama`
  provider route drops it, so streamed calls there have no counts. No cloud
  provider was part of this test.
- Some gateways send the usage event whether asked or not, and their
  clients read it. Behind one of those, set `AGENTICLEDGER_STREAM_USAGE=keep`
  or `[proxy] stream_usage = "keep"`: the ledger still asks, and relays the
  stream untouched, usage event included.
- To turn this off, set `AGENTICLEDGER_STREAM_USAGE=off` or
  `[proxy] stream_usage = "off"`. Every request then goes out as sent.

### When no usage comes back

If a call succeeds and reports no usage, `cost_usd` stays unknown. When a
budget or a run ceiling applies and the model has a price, the ledger also
stores an estimate in `budget_estimate_usd`, so the call still counts:

- Input: the request text at four characters per token, the same figure
  the pre-call reservation uses. A character outside ASCII (Chinese,
  Japanese, Cyrillic, emoji and so on) counts as six characters, because
  such text runs near one token per character. An image, audio clip or file sent inside
  the request as base64 counts as 1,000 tokens whatever its size, because
  its characters are not prompt text. Text with spaces in it is never
  treated as base64.
- Output: the text that actually came back (answer, visible thinking and
  tool calls) at four characters per token, rounded up, with the same
  rule for characters outside ASCII.
- A `max_tokens` that is zero or negative is ignored for the reservation,
  and an estimate is never below zero.
- Priced with the normal table and never more than the amount reserved
  for the call.
- A stream too large to keep (over `relay_max_bytes`) counts for its full
  reservation, because its size is not known.

This applies to every API format, streamed or not. Hidden reasoning tokens are not
part of the text, so the real charge can be higher than the estimate.

Spend means the same thing everywhere: recorded cost, plus these estimates.
Budgets, run ceilings, the daily spend alert, reports and the dashboard all
use that one total. Each total in the API comes with `estimated_cost_usd`,
the estimated part, and the dashboard marks such a total "includes
estimate". A refusal message that quotes spend names the estimated part too.

A model with no price gets no estimate. `[budgets] unpriced` decides what
happens to it: `allow` lets it through uncounted, `refuse` turns it away
while a budget applies. With no budget and no run ceiling, no estimate is
made and the call shows as unpriced.

## Add a model

1. Open the provider's file (or add a new `provider.json` next to them).
2. Add one line under `"models"`. Prices are USD per million tokens:

```json
"gpt-6-mini": {"input": 0.20, "output": 1.60}
```

3. If the provider bills prompt caching at rates that do not follow its
   usual convention, add them explicitly (also USD per million):

```json
"my-model": {"input": 1.00, "output": 2.00, "cache_read": 0.10, "cache_write": 1.25}
```

   Without explicit cache rates, the default read multiplier is 0.1× input
   for Anthropic and Bedrock, or 0.5× for OpenAI. OpenAI-style writes have
   no additional charge unless the pack specifies a write rate.

4. Add a golden assertion in `tests/test_pricing_packs.py` if you changed
   an existing price: the pack change and the golden change in the same
   PR are the review surface.
5. Run `pytest tests/test_pricing_packs.py`. The schema test names the
   exact file and key if something is off.

## How matching works

The ledger looks for a listed name inside the model ID. The longest
listed name wins, so `gpt-4o-mini` is never billed as `gpt-4o`. Dots and
dashes are the same thing, and a user override wins over a pack's
alternate spelling.

What may sit around the name without changing the price:

- **In front:** a provider, region or deployment wrapper, such as
  `openai/`, `azure/`, `anthropic.`, `us.anthropic.` or `vertex_ai/`.
  A letter or digit touching the front stops the match, so `foo3` is
  not billed as `o3`.
- **Behind:** a dated snapshot or version stamp (`-2025-10-06`,
  `-20250929`, `@20250929`, `-0613`, `-001`, `-v2`, `-v1:0`) or `-latest`
  (also written `@latest` or `:latest`). A snapshot takes the listed
  price unless the snapshot has its own entry.

Anything else behind the name is a different model and gets no price
from the shorter name. That covers a tier or a modality (`gpt-5-ultra`,
`gpt-4o-audio-preview`, `gpt-4-32k`) and a minor version (`gpt-5.3` does
not take the `gpt-5` price). Such a call is stored with no cost and shows
as unpriced until the model has its own entry or an override. An honest
unknown is better than a confident wrong number. The same rule applies to
every pack and to your own overrides, so an override named `my-model`
does not price `my-model-large`.

One thing is allowed for your own overrides only: a tag after a colon,
the way local runners write model names. An override named `llama3.2`
also prices `llama3.2:3b` and `llama3.2:latest`. Pack entries do not do
this, because a gateway tag such as `:free` can be a different price.

That is what lets a gateway id like
`us.anthropic.claude-3-5-sonnet-20241022-v2:0` or
`anthropic/claude-3.5-sonnet` resolve to the plain `claude-3-5-sonnet`
rate without its own entry. When you add a model, use its plain name
without a date suffix, and give every tier and minor version its own line.

Known models left unpriced on purpose: `gpt-4o-audio-preview` and
`gpt-4o-realtime-preview` bill text and audio tokens at different rates,
and a pack entry holds one input rate and one output rate.
`gpt-5-codex-mini` and `gpt-5.3-codex-spark` are unpriced because we could
not find their rates on an OpenAI page. `gemini-3-pro-preview`,
`gemini-3.5-flash`, `gemini-2.0-flash-lite` and `gemini-1.5-flash-8b` are
unpriced because they are not on Google's pricing page.
`gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen` and `gemini-helium`
are not in the pack yet, so they are unpriced too.

On December 22, 2026 we also added the models current agent tools send,
each read from the provider's own pricing page that day: `claude-haiku-5-5`,
`gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6.2-sol`, `gpt-6.2-astra`,
`gpt-6.3-astra`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`,
`gpt-5.3-chat-latest`, `gemini-3.8-flash`, `gemini-3.6-flash`,
`gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-3.1-pro-preview`
and `gemini-3-flash-preview`. `gpt-6-sol` and `gpt-6-luna` got their cached
input and cache write rates from the same page. Four limits to know:

- `claude-haiku-5-5` is priced for prompts up to 100,000 tokens. A larger
  prompt bills at five times that rate, and the ledger under-counts it.
- `gemini-3.8-flash` and `gemini-3.6-flash` use the rate Google lists from
  January 1, 2027. Until December 31, 2026 Google bills half of that, so
  the ledger over-counts those calls until then.
- `gemini-2.5-pro` is deprecated. Google's model page says requests to it
  are served by `gemini-3.8-flash` at that model's rates, so it carries the
  same rate and the same over-count until December 31, 2026.
- Long-context tiers (OpenAI above 272K input tokens, Gemini 3.1 Pro above
  200K) are not modelled.

While a budget applies, a call on a model with no price is not counted
unless you set `[budgets] unpriced = "refuse"`. If you use such a model,
give it a rate with `AGENTICLEDGER_PRICING`.

## Freshness: the drift bot and the checked date

Every pack carries a top-level "checked" date: when a human last
verified its prices against the provider's page. A weekly GitHub Action
compares our packs against the community price database (LiteLLM's
file) and opens a review PR when a comparable model's price moved; the
PR stays red until its golden assertions are updated, which is the
review working as designed. The top-level date is the last time the
whole pack was checked. When you add or correct single rows, leave that
date alone and write the rows and the day you checked them in the pack's
notes. Bump the top-level date only after checking every row.

## Notes and effective dates

JSON has no comments, so packs carry a top-level `"notes"` list and each
model accepts a `"note"` string (for example an introductory rate with
its end date). Notes are for humans; the loader ignores them.

## Refreshing prices without upgrading

`agenticledger pricing update` fetches the current packs from the
repository into `~/.agenticledger/pricing/`, where they override the
built-ins at startup. Everything is validated before a single byte is
installed, and a bad response changes nothing. This is the only
price-related network call the CLI makes, and only when you run it: the
ledger never fetches anything on its own. Restart the proxy to apply; delete the folder to
return to the built-in prices.

## Runtime overrides (users, not contributors)

`AGENTICLEDGER_PRICING` (inline JSON) and `AGENTICLEDGER_PRICING_FILE`
still override everything at startup, for private models and negotiated
rates. Overrides use the list form: `{"my-model": [in, out]}` or
`[in, out, cache_read, cache_write]`.

## Calls recorded before a price existed

A call made before its model was in the table is stored with no cost and
shows as unpriced. Once a price exists (a pack update, a new release, or
an override), give those calls one: the **Reprice unpriced calls** button
on the Settings page, or

```bash
agenticledger pricing reprice            # the everyday ledger
agenticledger pricing reprice --name demo
```

Only calls with no cost are touched; nothing already priced changes. The
action is written to the audit trail with the count.
