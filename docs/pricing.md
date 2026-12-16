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
for Gemini 2.5, and [Jev](https://openrouter.ai/typesafe). The Gemini 2.5 Pro
pack uses the standard short-context tier. Apply custom rates if your
deployment consistently uses the long-context tier. Gateway model IDs
and regional deployments can have different billing.

The same check covered standard cached-input rates for GPT-4.1,
GPT-5, o3 and o4-mini plus the [o1-mini rates](https://developers.openai.com/api/docs/models/o1-mini),
using [OpenAI pricing](https://developers.openai.com/api/docs/pricing) and
individual model cards. Other pack entries retain their earlier verification
dates. Estimates can differ from regional, negotiated, batch, long-context
or gateway charges. A provider may omit usage on an interrupted stream.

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

Patterns match complete names inside a model ID. Letters or digits touching
either end prevent a match, so `foo3` stays unpriced. The longest match
wins. Dots and dashes are equivalent, with user overrides taking precedence
over a pack's alternate spelling. That is what lets a gateway id
like `us.anthropic.claude-3-5-sonnet-20241022-v2:0` or
`anthropic/claude-3.5-sonnet` resolve to the plain `claude-3-5-sonnet`
rate without its own entry. Add the most specific pattern that is stable
across gateways, usually the model family name without date suffixes.

## Freshness: the drift bot and the checked date

Every pack carries a top-level "checked" date: when a human last
verified its prices against the provider's page. A weekly GitHub Action
compares our packs against the community price database (LiteLLM's
file) and opens a review PR when a comparable model's price moved; the
PR stays red until its golden assertions are updated, which is the
review working as designed. When you touch a pack, bump its checked
date.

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
