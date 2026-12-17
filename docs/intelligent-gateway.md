# Intelligent gateway

The proxy normally forwards the requested model. Optional rules let you run
a controlled model trial, use a fallback when capacity runs out, and reuse
answers to repeated FAQ questions. A [cost recommendation](cost-optimization.md)
never activates a route. Review the evidence and choose the traffic share.

## Try the simulated support desk

[Start the local demo](replay-evaluation.md#try-the-support-desk-demo). Open
[Settings → Intelligent gateway](http://127.0.0.1:8097/app#/settings).
Send the following request once. The demo provider rejects the first model
with HTTP 429. The gateway tries the configured fallback and returns the
order lookup requested by the second model. No tool runs.

```sh
curl -i http://127.0.0.1:8097/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'x-agenticledger-session-id: gateway-5183' \
  -d '{"model":"support-auto","messages":[{"role":"user","content":"Where is my order 5183? Will it arrive on Friday?"}],"tools":[{"type":"function","function":{"name":"lookup_order","parameters":{"type":"object"}}}]}'
```

Look for `x-agenticledger-model: demo-original` and
`x-agenticledger-attempts: 2`. Now send four requests without tools.

```sh
for i in 1 2 3 4; do
  curl -sS -D - -o /dev/null http://127.0.0.1:8097/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -H "x-agenticledger-session-id: gateway-answer-$i" \
    -d '{"model":"support-auto","messages":[{"role":"user","content":"Where is my order 5183? Will it arrive on Friday?"},{"role":"assistant","content":"The carrier confirmed Friday."}]}' | grep -i x-agenticledger-model
done
```

Choose **Refresh gateway**. With no other traffic, three additional attempts
go to demo-balanced and one to demo-original. The demo leaves caching off.

## Configure a trial

Add these rules to `agenticledger.toml`, substitute models available through
your upstream, restart the ledger and request the model `support-auto`.
The weights below send one in ten short, tool-free calls to the trial model.
Check your model capabilities and prices before sending real traffic.

```toml
[[gateway.routes]]
provider = "openai"
model = "support-auto"
tools = false
max_bytes = 4096
targets = { "gpt-4o" = 9, "gpt-4o-mini" = 1 }
fallbacks = ["gpt-4.1-mini"]

[[gateway.routes]]
provider = "openai"
model = "support-auto"
targets = { "gpt-4o" = 1 }
```

- The first match wins. Match an exact, case-sensitive requested model and
  provider. OpenAI supports Chat Completions and Responses. Anthropic supports
  Messages. Only the standard POST paths participate, including run-prefixed
  paths. Replay, token counting, Azure deployment paths and Bedrock bypass
  these rules. Unmatched calls keep the requested model, so give a synthetic
  alias an unconditional final rule.
- Optional `max_bytes` measures the complete incoming body in bytes.
  `tools` checks for nonempty tools or functions. Omit either condition
  to accept all sizes or both tool modes.
- Use 1–16 target models with positive integer weights up to 10,000.
  Smooth weighted round robin chooses one primary per matching request.
  Shares are per process, independent of latency. A caller can receive
  different models within one session. Cache hits and blocked requests
  can make actual upstream attempts differ from the configured shares.
- Configure up to three separate fallback models in order. Connection
  failures before sending, HTTP 429, 502, 503, 504 and 529 can trigger
  fallback. Authentication errors, read/write timeouts and partial streams
  end the attempt. A failed provider or intermediary can still charge
  for work. The ledger records the final attempt as one call, with total
  elapsed latency. Check upstream billing before enabling retries for
  expensive or stateful work.
- All attempts keep the same upstream, provider credentials and API format.
  Fleet and team policy must allow the requested name, selected model and
  fallbacks. Budget admission reserves the highest estimated cost in that
  sequence. The gateway checks for operator stops before retrying.
- To roll back, send the original model name again or set its weight as the
  only target and restart. Removing the rule while callers still use a
  synthetic alias forwards that alias unchanged.

`AGENTICLEDGER_GATEWAY` accepts the gateway table as JSON and overrides
the file. For example, a single-model rule looks like this.

```json
{"routes":[{"provider":"openai","model":"support-auto","targets":{"gpt-4o":1}}]}
```

## Optional semantic caching

Use this only for stable public FAQs with low consequences for a wrong
answer. Similarity can miss changes in names, dates, instructions or intent.
Keep personalized, dynamic and consequential answers out of the cache.
A hit bypasses provider authentication and moderation until expiry.
Use a trusted client that sets the user and session IDs, and clear the
cache if an upstream credential or access policy changes.

Add a dedicated rule and configure a trusted local embedding server.
The service must accept an OpenAI-compatible `POST /v1/embeddings` on
IPv4 loopback. Replace the example model and port with your local values.

```toml
[[gateway.routes]]
provider = "openai"
model = "public-faq"
targets = { "gpt-4o-mini" = 1 }
semantic_cache = true

[gateway.cache]
model = "local-embeddings"
port = 8081
threshold = 0.99
ttl_seconds = 60
capacity = 128
```

Send `x-agenticledger-cache: semantic`, explicit `x-agenticledger-user-id`
and `x-agenticledger-session-id` headers and an authorization, API or ingest
key. Only non-streaming Chat Completions with one plain user message
(up to 2,048 characters), explicit temperature zero and optional output
limits qualify. Queries, cookies, idempotency keys, client Cache-Control,
tools, system messages, metadata-only capture and enabled redaction bypass
the cache.

The local embedding service receives the text and embedding model on each
eligible lookup. It receives no caller headers. Use an offline service with
appropriate logging settings. A failed lookup proceeds to the primary model.
Scope includes a digest of headers other than content length, path, options,
selected model, numeric terms and common English negations. Within that scope
the highest cosine similarity must reach the threshold (0.9–1). Evaluate
the threshold on representative paraphrases and near misses.

The worker holds normalized vectors and short completed primary answers in
memory. Entries expire after 1–3,600 seconds, with a limit of 1–1,024 entries.
Oldest entries leave first. A hit returns a new chat completion ID with zero
generation tokens and cost. Local embedding compute is excluded. Clearing
the cache, erasing users or sessions, purging stored calls and restarting
invalidate entries. The normal ledger retention policy still applies to
captured calls.

## Observe traffic

Routed responses include `x-agenticledger-model`,
`x-agenticledger-attempts` and `x-agenticledger-cache` (hit, miss or
bypass). A hit has zero upstream generation attempts. Fleet administrators
can inspect `GET /api/gateway` and clear this worker's cache with
`DELETE /api/gateway/cache` from Settings. The latter is audited.
`/metrics` includes aggregate `agenticledger_gateway_*` counters for
routed requests, fallback attempts, hits, misses and embedding errors.
Counters and rotation state reset on restart.
